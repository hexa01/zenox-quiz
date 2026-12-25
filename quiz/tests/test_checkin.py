"""Attendance and QR check-in: modes, codes, the session pass, the organiser pages."""

import json
from datetime import datetime, timedelta, timezone as dt_timezone
from unittest import mock
from urllib.parse import parse_qs, urlparse

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from .. import views
from ..admin import duplicate_workshop
from ..admin_site import today as dashboard_today
from ..exports import BOM
from ..models import (
    CHECKIN_CODE_TOLERANCE, Attempt, Attendance, QuizEntry, SignupSource, Workshop,
    checked_in_counts, checkin_window_seconds, mark_attended,
)
from .test_admin import parse_csv as rows_of
from .base import Base, at, minutes, next_phone, seconds

OFF, OPEN, QR, ROTATING = "off", "open", "qr", "rotating"
EXPIRED = "That check-in code has expired. Scan the code at the stall again."


class CheckinBase(Base):
    def make_event(self, mode=QR, slug="stall-day", days_from_now=0, **kw):
        kw.setdefault("name", "Stall Day")
        kw.setdefault("starts_on", timezone.localdate() + timedelta(days=days_from_now))
        return Workshop.objects.create(
            slug=slug, kind=Workshop.EVENT, checkin_mode=mode, **kw
        )

    def page(self, event):
        return event.get_absolute_url()

    def scan_url(self, event, code=None):
        url = reverse("checkin_scan", args=[event.slug])
        if code is None:
            code = event.current_code()
        return f"{url}?c={code}" if code else url

    def scan(self, event, code=None, client=None):
        return (client or self.client).get(self.scan_url(event, code))

    def press(self, event, client=None, follow=False):
        return (client or self.client).post(
            reverse("checkin", args=[event.slug]), follow=follow
        )

    def state(self, event, client=None):
        response = (client or self.client).get(self.page(event))
        self.assertEqual(response.status_code, 200)
        return response.context["checkin"]["state"]

    def said(self, response):
        return [str(m) for m in response.context["messages"]]


# --------------------------------------------------------------------------- model


class ModelTests(CheckinBase):
    def test_check_in_is_off_by_default_and_every_programme_has_its_own_secret(self):
        a = Workshop.objects.create(name="A", slug="a")
        b = Workshop.objects.create(name="B", slug="b")
        self.assertEqual(a.checkin_mode, OFF)
        self.assertEqual(len(a.checkin_secret), 32)
        self.assertNotEqual(a.checkin_secret, b.checkin_secret)
        secret = a.checkin_secret
        a.name = "A again"
        a.save()
        self.assertEqual(Workshop.objects.get(pk=a.pk).checkin_secret, secret)

    def test_a_programme_from_before_the_migration_was_given_a_secret(self):
        # Created by migration 0003; the secret can only have come from migration 0008.
        self.assertEqual(self.workshop.checkin_mode, OFF)
        self.assertEqual(len(self.workshop.checkin_secret), 32)

    def test_a_partial_save_still_stores_a_missing_secret(self):
        Workshop.objects.filter(pk=self.workshop.pk).update(checkin_secret="")
        workshop = Workshop.objects.get(pk=self.workshop.pk)
        workshop.is_active = True
        workshop.save(update_fields=["is_active"])
        self.assertTrue(Workshop.objects.get(pk=workshop.pk).checkin_secret)

    def test_off_and_open_need_no_code(self):
        self.assertEqual(self.make_event(OFF, slug="x").current_code(), "")
        self.assertFalse(Workshop.objects.get(slug="x").code_is_valid(""))
        event = self.make_event(OPEN)
        self.assertEqual(event.current_code(), "")
        self.assertTrue(event.code_is_valid(""))

    def test_printed_code_is_stable_and_belongs_to_one_programme(self):
        event, other = self.make_event(QR), self.make_event(QR, slug="other")
        code = event.current_code()
        self.assertEqual(len(code), 16)
        with at(self.now + timedelta(days=3)):
            self.assertEqual(event.current_code(), code)
            self.assertTrue(event.code_is_valid(code))
        self.assertFalse(other.code_is_valid(code))
        for junk in ["", "x", code[:-1], code + "x", None, "ü" * 16]:
            self.assertFalse(event.code_is_valid(junk), junk)

    def test_changing_code_lasts_its_window_and_the_next(self):
        self.assertEqual(CHECKIN_CODE_TOLERANCE, 1)
        event = self.make_event(ROTATING)
        for window in (20, 45, 60):
            with self.subTest(window=window), override_settings(CHECKIN_ROTATE_SECONDS=window):
                start = datetime.fromtimestamp(
                    1_800_000_000 // window * window, tz=dt_timezone.utc
                )
                code = event.current_code(start)
                self.assertEqual(len(code), 10)
                self.assertEqual(event.current_code(start + seconds(window - 1)), code)
                self.assertNotEqual(event.current_code(start + seconds(window)), code)
                for after, ok in [
                    (0, True), (window - 1, True), (window, True), (2 * window - 1, True),
                    (2 * window, False), (20 * window, False),
                ]:
                    self.assertEqual(event.code_is_valid(code, start + seconds(after)), ok, after)
                self.assertFalse(event.code_is_valid(code, start - seconds(1)))  # not early
                self.assertEqual(event.checkin_seconds_left(start), window)
                self.assertEqual(event.checkin_seconds_left(start + seconds(window - 1)), 1)
                # Shown at the very end of its window, it still has a whole window to go.
                late = event.current_code(start + seconds(window - 1))
                self.assertTrue(event.code_is_valid(late, start + seconds(2 * window - 1)))

    def test_rotation_speed_is_a_setting_with_a_floor(self):
        with override_settings(CHECKIN_ROTATE_SECONDS=90):
            self.assertEqual(checkin_window_seconds(), 90)
        with override_settings(CHECKIN_ROTATE_SECONDS=3):
            self.assertEqual(checkin_window_seconds(), 10)

    def test_open_today_follows_the_dates_the_mode_and_visibility(self):
        self.assertTrue(self.make_event(QR, slug="a").checkin_open_today)
        self.assertFalse(self.make_event(OFF, slug="b").checkin_open_today)
        self.assertFalse(self.make_event(QR, slug="c", is_active=False).checkin_open_today)
        self.assertFalse(self.make_event(QR, slug="d", days_from_now=1).checkin_open_today)
        self.assertFalse(self.make_event(QR, slug="e", days_from_now=-1).checkin_open_today)
        long = self.make_event(
            QR, slug="f", days_from_now=-2, ends_on=timezone.localdate()
        )
        self.assertTrue(long.checkin_open_today)  # the last day counts

    def test_mark_attended_is_safe_to_repeat_and_skips_staff(self):
        event, student = self.make_event(), self.make_user()
        first = mark_attended(student, event, Attendance.CHECKIN)
        again = mark_attended(student, event, Attendance.QUIZ)
        self.assertEqual(first.pk, again.pk)
        self.assertEqual(again.source, Attendance.CHECKIN)
        self.assertEqual(first.day, timezone.localdate())
        self.assertIsNone(mark_attended(self.make_staff(), event, Attendance.CHECKIN))
        self.assertEqual(Attendance.objects.count(), 1)

    def test_mark_attended_survives_the_race_for_the_same_row(self):
        from django.db import IntegrityError

        event, student = self.make_event(), self.make_user()
        row = Attendance.objects.create(user=student, workshop=event, day=timezone.localdate())
        with mock.patch.object(
            Attendance.objects, "get_or_create", side_effect=IntegrityError("race")
        ):
            self.assertEqual(mark_attended(student, event, Attendance.CHECKIN).pk, row.pk)


# --------------------------------------------------------------------------- the page


class PageStateTests(CheckinBase):
    def test_states_for_each_mode_and_kind_of_visitor(self):
        student, staff = self.make_user(), self.make_staff()
        expected = {
            OFF: ("hidden", "hidden", "hidden"),
            OPEN: ("login", "ready", "staff"),
            QR: ("scan", "scan", "staff"),
            ROTATING: ("scan", "scan", "staff"),
        }
        for mode, (anonymous, logged_in, as_staff) in expected.items():
            event = self.make_event(mode, slug=f"e-{mode}")
            with self.subTest(mode=mode):
                self.client.logout()
                self.assertEqual(self.state(event), anonymous)
                self.login(student)
                self.assertEqual(self.state(event), logged_in)
                self.login(staff)
                self.assertEqual(self.state(event), as_staff)

    def test_block_wording_for_the_qr_modes(self):
        event = self.make_event(QR)
        action = f'action="{reverse("checkin", args=[event.slug])}"'
        html = self.client.get(self.page(event)).content.decode()
        self.assertIn("Scan the QR code at the Zenox stall to check in", html)
        self.assertNotIn(action, html)
        self.scan(event)
        response = self.client.get(self.page(event))  # scanned, logged out
        self.assertEqual(response.context["checkin"]["state"], "login")
        html = response.content.decode()
        self.assertIn("Log in or create your account to finish checking in.", html)
        self.assertIn(f"/login/?next={self.page(event)}", html)
        self.assertIn(f"/signup/?from={event.slug}&amp;next={self.page(event)}", html)
        self.assertNotIn(action, html)
        self.login(self.make_user())
        response = self.client.get(self.page(event))
        self.assertEqual(response.context["checkin"]["state"], "done")
        html = response.content.decode()
        self.assertIn("You&#x27;re checked in", html)
        self.assertIn("Checked in</span>", html)  # words and the tick, not colour alone
        self.assertNotIn(action, html)  # never a button in the QR modes

    def test_open_mode_has_the_one_button(self):
        event = self.make_event(OPEN)
        action = f'action="{reverse("checkin", args=[event.slug])}"'
        self.assertNotIn(action, self.client.get(self.page(event)).content.decode())
        self.login(self.make_user())
        html = self.client.get(self.page(event)).content.decode()
        self.assertEqual(html.count(action), 1)
        self.assertIn(">Check in</button>", html)
        html = self.press(event, follow=True).content.decode()
        self.assertIn("Checked in</span>", html)
        self.assertNotIn(">Check in</button>", html)

    def test_not_today_says_when_and_a_finished_event_shows_nothing(self):
        coming = self.make_event(QR, slug="soon", days_from_now=2)
        response = self.client.get(self.page(coming))
        self.assertEqual(response.context["checkin"]["state"], "not_today")
        self.assertEqual(response.context["checkin"]["opens_on"], coming.starts_on)
        self.assertContains(response, "Check-in opens on")
        over = self.make_event(QR, slug="over", days_from_now=-1)
        response = self.client.get(self.page(over))
        self.assertEqual(response.context["checkin"]["state"], "hidden")
        self.assertNotContains(response, "checkin-title")

    def test_workshops_can_use_it_too(self):
        self.workshop.checkin_mode = OPEN
        self.workshop.starts_on = timezone.localdate()
        self.workshop.save()
        self.login(self.make_user())
        response = self.client.get(reverse("workshop_detail", args=[self.workshop.slug]))
        self.assertEqual(response.context["checkin"]["state"], "ready")
        self.press(self.workshop)
        self.assertEqual(Attendance.objects.filter(workshop=self.workshop).count(), 1)

    def test_hub_and_lists_have_no_check_in(self):
        event = self.make_event(OPEN)
        self.login(self.make_user())
        for name in ["home", "events", "workshops"]:
            response = self.client.get(reverse(name))
            self.assertNotContains(response, "checkin-title")
            self.assertNotContains(response, reverse("checkin", args=[event.slug]))


# --------------------------------------------------------------------------- scanning


class ScanTests(CheckinBase):
    def test_scanning_while_logged_in_is_the_check_in(self):
        for mode in (QR, ROTATING):
            with self.subTest(mode=mode):
                event = self.make_event(mode, slug=f"e-{mode}")
                student = self.make_user(f"{mode}@example.com")
                self.login(student)
                response = self.scan(event)
                self.assertRedirects(response, self.page(event), fetch_redirect_response=False)
                self.assertNotIn("c=", response["Location"])  # the code leaves the address
                row = Attendance.objects.get(workshop=event)
                self.assertEqual(
                    (row.user, row.day, row.source), (student, timezone.localdate(), "checkin")
                )
                response = self.client.get(self.page(event))
                self.assertEqual(self.said(response), ["You're checked in."])
                self.assertEqual(response.context["checkin"]["state"], "done")
                self.assertNotIn("checkin", self.client.session)  # no pass was needed

    def test_scanning_twice_changes_nothing(self):
        event = self.make_event(QR)
        self.login(self.make_user())
        self.scan(event)
        first = Attendance.objects.get()
        with at(self.now + minutes(5)):
            response = self.client.get(self.scan_url(event), follow=True)
        self.assertEqual(self.said(response)[-1], "You're already checked in.")
        self.assertEqual(Attendance.objects.get().created_at, first.created_at)

    def test_a_prefetch_or_link_preview_records_nothing(self):
        event = self.make_event(QR)
        student = self.make_user()
        self.login(student)
        preview = self.client_class()  # no cookies, like a messaging app fetching the link
        response = preview.get(self.scan_url(event))
        self.assertRedirects(response, self.page(event), fetch_redirect_response=False)
        preview.get(self.page(event))
        self.assertEqual(Attendance.objects.count(), 0)
        self.assertEqual(self.state(event), "scan")  # and it gave the student nothing

    def test_wrong_code_is_refused_with_a_message(self):
        event = self.make_event(QR)
        self.login(self.make_user())
        response = self.client.get(self.scan_url(event, "not-the-code"), follow=True)
        self.assertEqual(self.said(response), [EXPIRED])
        self.assertEqual(response.context["checkin"]["state"], "scan")
        self.assertEqual(self.press(event).status_code, 302)
        self.assertEqual(Attendance.objects.count(), 0)
        anonymous = self.client_class()
        anonymous.get(self.scan_url(event, "not-the-code"))
        self.assertEqual(self.state(event, client=anonymous), "scan")  # no pass either

    def test_the_bare_address_goes_to_the_page_quietly(self):
        event = self.make_event(QR)
        self.login(self.make_user())
        response = self.client.get(reverse("checkin", args=[event.slug]), follow=True)
        self.assertRedirects(response, self.page(event))
        self.assertEqual(self.said(response), [])
        self.assertEqual(response.context["checkin"]["state"], "scan")
        self.assertEqual(Attendance.objects.count(), 0)

    @override_settings(CHECKIN_ROTATE_SECONDS=40)
    def test_changing_code_works_now_and_a_forwarded_link_dies(self):
        event = self.make_event(ROTATING)
        link = self.scan_url(event)  # what the screen shows at self.now
        friend = self.client_class()
        friend.force_login(self.make_user("friend@example.com", "Friend"))
        with at(self.now + seconds(2 * 40 + 1)):  # past its window and the one after
            response = friend.get(link, follow=True)
            self.assertEqual(self.said(response), [EXPIRED])
            self.assertEqual(response.context["checkin"]["state"], "scan")
            self.press(event, client=friend)
            logged_out = self.client_class()
            logged_out.get(link)
            self.assertEqual(self.state(event, client=logged_out), "scan")
        self.assertEqual(Attendance.objects.count(), 0)
        self.login(self.make_user())
        self.client.get(link)  # at the stall, straight away
        self.assertEqual(Attendance.objects.count(), 1)

    def test_another_programmes_code_is_no_use(self):
        event, other = self.make_event(QR), self.make_event(QR, slug="other", name="Other")
        self.login(self.make_user())
        response = self.client.get(self.scan_url(event, other.current_code()), follow=True)
        self.assertEqual(self.said(response), [EXPIRED])
        self.assertEqual(Attendance.objects.count(), 0)
        self.scan(other)
        self.assertEqual(self.state(other), "done")
        self.assertEqual(self.state(event), "scan")
        self.assertEqual(list(Attendance.objects.values_list("workshop", flat=True)), [other.pk])

    def test_staff_are_never_recorded(self):
        event = self.make_event(QR)
        self.login(self.make_staff())
        response = self.client.get(self.scan_url(event), follow=True)
        self.assertEqual(
            self.said(response), ["Staff accounts are not counted, so nothing was recorded."]
        )
        self.assertEqual(response.context["checkin"]["state"], "staff")
        self.press(event)
        self.assertEqual(Attendance.objects.count(), 0)

    def test_scan_before_the_first_day_says_when_it_opens(self):
        event = self.make_event(QR, days_from_now=2)
        self.login(self.make_user())
        response = self.client.get(self.scan_url(event), follow=True)
        first = event.starts_on
        self.assertEqual(
            self.said(response), [f"Check-in opens on {first:%a} {first.day} {first:%b}."]
        )
        self.assertEqual(response.context["checkin"]["state"], "not_today")
        self.press(event)
        self.assertEqual(Attendance.objects.count(), 0)

    def test_scan_after_the_last_day_or_with_check_in_off(self):
        self.login(self.make_user())
        over = self.make_event(QR, slug="over", days_from_now=-1)
        response = self.client.get(self.scan_url(over), follow=True)
        self.assertEqual(self.said(response), ["Check-in for this event is over."])
        off = self.make_event(OFF, slug="off")
        response = self.client.get(self.scan_url(off, "anything"), follow=True)
        self.assertEqual(self.said(response), ["Check-in is not open here."])
        for event in (over, off):
            self.press(event)
        self.assertEqual(Attendance.objects.count(), 0)

    def test_multi_day_event_needs_a_scan_each_day(self):
        today = timezone.localdate()
        event = self.make_event(QR, ends_on=today + timedelta(days=1))
        self.login(self.make_user())
        self.scan(event)
        self.assertEqual(self.state(event), "done")
        with at(self.now + timedelta(days=1)):
            self.assertEqual(self.state(event), "scan")  # yesterday does not count
            self.scan(event)
            self.assertEqual(self.state(event), "done")
        with at(self.now + timedelta(days=2)):
            self.scan(event)
            self.assertEqual(self.state(event), "hidden")
        days = sorted(Attendance.objects.values_list("day", flat=True))
        self.assertEqual(days, [today, today + timedelta(days=1)])

    def test_inactive_programme_is_a_404(self):
        event = self.make_event(QR, is_active=False)
        self.assertEqual(self.scan(event).status_code, 404)
        self.login(self.make_user())
        self.assertEqual(self.scan(event).status_code, 404)
        self.assertEqual(self.press(event).status_code, 404)
        self.assertEqual(self.client.get("/check-in/no-such-thing/").status_code, 404)
        self.assertEqual(Attendance.objects.count(), 0)


# --------------------------------------------------------------------------- the pass


class PassTests(CheckinBase):
    """Scanning while logged out: the pass, and the check-in finishing by itself."""

    def test_scan_then_sign_up_checks_in_on_return_with_no_button(self):
        event = self.make_event(ROTATING)
        self.scan(event)
        self.assertEqual(self.state(event), "login")
        self.assertEqual(Attendance.objects.count(), 0)
        response = self.client.post(
            reverse("signup"),
            {
                "full_name": "New Student", "email": "new@example.com", "phone": next_phone(),
                "password": "secret123", "from": event.slug, "next": self.page(event),
            },
            follow=True,
        )
        self.assertRedirects(response, self.page(event))
        self.assertEqual(self.said(response), ["You're checked in."])
        self.assertEqual(response.context["checkin"]["state"], "done")
        source = SignupSource.objects.get()
        self.assertEqual(source.workshop, event)  # signup tracking still works
        row = Attendance.objects.get()
        self.assertEqual((row.user, row.workshop, row.source), (source.user, event, "checkin"))
        self.assertNotIn("checkin", self.client.session)  # the pass is used up
        again = self.client.get(self.page(event))
        self.assertEqual(self.said(again), [])
        self.assertEqual(Attendance.objects.count(), 1)

    def test_scan_then_log_in_checks_in_on_return(self):
        event = self.make_event(QR)
        self.make_user("old@example.com", password="secret123")
        self.scan(event)
        response = self.client.post(
            reverse("login") + f"?next={self.page(event)}",
            {"username": "old@example.com", "password": "secret123"},
            follow=True,
        )
        self.assertRedirects(response, self.page(event))
        self.assertEqual(self.said(response), ["You're checked in."])
        self.assertEqual(Attendance.objects.count(), 1)

    def test_pass_runs_out_after_fifteen_minutes(self):
        self.assertEqual(views.CHECKIN_PASS_SECONDS, 15 * 60)
        event = self.make_event(QR)
        self.scan(event)
        with at(self.now + minutes(14)):
            self.assertEqual(self.state(event), "login")
        with at(self.now + minutes(16)):
            self.assertEqual(self.state(event), "scan")
            self.login(self.make_user())
            self.assertEqual(self.state(event), "scan")
            response = self.press(event, follow=True)
            self.assertEqual(
                self.said(response), ["Scan the QR code at the Zenox stall to check in."]
            )
        self.assertEqual(Attendance.objects.count(), 0)

    def test_pass_still_good_after_fourteen_minutes_of_signing_up(self):
        event = self.make_event(QR)
        self.scan(event)
        with at(self.now + minutes(14)):
            self.login(self.make_user())
            self.assertEqual(self.state(event), "done")
        self.assertEqual(Attendance.objects.count(), 1)

    def test_pass_is_for_one_programme(self):
        event, other = self.make_event(QR), self.make_event(QR, slug="other", name="Other")
        self.scan(event)
        self.login(self.make_user())
        self.assertEqual(self.state(other), "scan")
        self.assertEqual(Attendance.objects.count(), 0)
        self.assertEqual(self.state(event), "done")
        self.assertEqual(Attendance.objects.get().workshop, event)

    def test_pass_does_not_check_staff_in(self):
        event = self.make_event(QR)
        self.scan(event)
        self.login(self.make_staff())
        self.assertEqual(self.state(event), "staff")
        self.assertEqual(Attendance.objects.count(), 0)

    def test_pass_is_no_use_on_another_day(self):
        event = self.make_event(QR)
        self.scan(event)
        Workshop.objects.filter(pk=event.pk).update(
            starts_on=timezone.localdate() + timedelta(days=1)
        )
        self.login(self.make_user())
        self.assertEqual(self.state(event), "not_today")
        response = self.press(event, follow=True)
        self.assertEqual(self.said(response), ["Check-in is not open right now."])
        self.assertEqual(Attendance.objects.count(), 0)

    def test_pass_is_gone_after_logging_out(self):
        event = self.make_event(QR)
        self.scan(event)
        self.client.post(reverse("logout"))
        self.assertEqual(self.state(event), "scan")

    def test_button_endpoint_still_works_with_a_pass(self):
        event = self.make_event(QR)
        self.scan(event)
        self.login(self.make_user())
        response = self.press(event, follow=True)  # without loading the page first
        self.assertEqual(self.said(response), ["You're checked in."])
        self.assertEqual(Attendance.objects.count(), 1)
        self.assertNotIn("checkin", self.client.session)

    def test_junk_in_the_session_is_ignored(self):
        event = self.make_event(QR)
        self.login(self.make_user())
        for junk in ["yes", {event.slug: "soon"}, [event.slug], {event.slug: None}]:
            session = self.client.session
            session["checkin"] = junk
            session.save()
            self.assertEqual(self.state(event), "scan")
        self.assertEqual(Attendance.objects.count(), 0)


# --------------------------------------------------------------------------- checking in


class CheckinTests(CheckinBase):
    def test_post_without_a_pass_is_refused_for_both_qr_modes(self):
        self.login(self.make_user())
        for mode in (QR, ROTATING):
            event = self.make_event(mode, slug=f"e-{mode}")
            response = self.press(event, follow=True)
            self.assertEqual(
                self.said(response), ["Scan the QR code at the Zenox stall to check in."]
            )
        self.assertEqual(Attendance.objects.count(), 0)

    def test_open_mode_needs_no_scan(self):
        event = self.make_event(OPEN)
        student = self.make_user()
        self.login(student)
        response = self.press(event, follow=True)
        self.assertEqual(self.said(response), ["You're checked in."])
        self.assertEqual(response.context["checkin"]["state"], "done")
        row = Attendance.objects.get()
        self.assertEqual(
            (row.user, row.workshop, row.day, row.source),
            (student, event, timezone.localdate(), "checkin"),
        )

    def test_second_post_changes_nothing(self):
        event = self.make_event(OPEN)
        self.login(self.make_user())
        self.press(event)
        first = Attendance.objects.get()
        with at(self.now + minutes(5)):
            response = self.press(event, follow=True)
        self.assertEqual(self.said(response)[-1], "You're already checked in.")
        self.assertEqual(Attendance.objects.get().created_at, first.created_at)

    def test_get_never_records(self):
        event = self.make_event(OPEN)
        self.login(self.make_user())
        for url in [reverse("checkin", args=[event.slug]), self.scan_url(event, "x"), self.page(event)]:
            self.client.get(url, follow=True)
        self.assertEqual(Attendance.objects.count(), 0)

    def test_anonymous_post_is_sent_to_log_in_and_back_to_the_page(self):
        event = self.make_event(OPEN)
        response = self.press(event)
        self.assertRedirects(
            response, f"/login/?next={self.page(event)}", fetch_redirect_response=False
        )
        self.assertEqual(Attendance.objects.count(), 0)

    def test_post_needs_the_csrf_token(self):
        event = self.make_event(OPEN)
        strict = self.client_class(enforce_csrf_checks=True)
        strict.force_login(self.make_user())
        strict.post(reverse("checkin", args=[event.slug]))
        self.assertEqual(Attendance.objects.count(), 0)

    def test_staff_are_never_recorded(self):
        event = self.make_event(OPEN)
        self.login(self.make_staff())
        response = self.press(event, follow=True)
        self.assertEqual(
            self.said(response), ["Staff accounts are not counted, so nothing was recorded."]
        )
        self.assertEqual(Attendance.objects.count(), 0)

    def test_outside_the_dates_is_refused(self):
        event = self.make_event(OPEN)
        self.login(self.make_user())
        with at(self.now + timedelta(days=1)):
            response = self.press(event, follow=True)
            self.assertEqual(self.said(response), ["Check-in is not open right now."])
        with at(self.now - timedelta(days=1)):
            self.press(event)
        self.assertEqual(Attendance.objects.count(), 0)

    def test_multi_day_event_needs_a_check_in_each_day(self):
        today = timezone.localdate()
        event = self.make_event(OPEN, ends_on=today + timedelta(days=1))
        student = self.make_user()
        self.login(student)
        self.press(event)
        self.assertEqual(self.state(event), "done")
        with at(self.now + timedelta(days=1)):
            self.assertEqual(self.state(event), "ready")  # yesterday does not count
            self.press(event)
            self.assertEqual(self.state(event), "done")
        with at(self.now + timedelta(days=2)):
            self.assertEqual(self.state(event), "hidden")
            self.press(event)
        days = sorted(Attendance.objects.values_list("day", flat=True))
        self.assertEqual(days, [today, today + timedelta(days=1)])


# --------------------------------------------------------------------------- quizzes count


class TakingPartTests(CheckinBase):
    def test_entering_a_quiz_marks_attendance(self):
        quiz = self.make_quiz("upcoming", entry_opens_at=self.now - minutes(1))
        student = self.make_user()
        self.login(student)
        self.client.post(reverse("quiz_enter", args=[quiz.pk]))
        self.client.post(reverse("quiz_enter", args=[quiz.pk]))
        row = Attendance.objects.get()
        self.assertEqual(
            (row.user, row.workshop, row.day, row.source),
            (student, self.workshop, timezone.localdate(), "quiz"),
        )

    def test_starting_a_quiz_marks_attendance_once(self):
        quiz = self.make_quiz("live")
        student = self.make_user()
        self.login(student)
        self.client.post(reverse("quiz_start", args=[quiz.pk]))
        self.client.post(reverse("quiz_start", args=[quiz.pk]))
        self.assertEqual(Attendance.objects.get().source, "quiz")
        self.assertEqual(Attempt.objects.count(), 1)

    def test_a_check_in_made_first_is_kept(self):
        event = self.make_event(OPEN)
        quiz = self.make_quiz("live", workshop=event)
        self.login(self.make_user())
        self.press(event)
        self.client.post(reverse("quiz_start", args=[quiz.pk]))
        self.assertEqual(Attendance.objects.get().source, "checkin")

    def test_staff_test_runs_are_not_attendance(self):
        quiz = self.make_quiz("live", entry_opens_at=self.now - minutes(10))
        self.login(self.make_staff())
        self.client.post(reverse("quiz_start", args=[quiz.pk]))
        self.assertEqual(Attempt.objects.count(), 1)
        self.assertEqual(Attendance.objects.count(), 0)

    def test_a_failure_in_attendance_cannot_stop_a_quiz(self):
        quiz = self.make_quiz("live", entry_opens_at=self.now - minutes(1))
        self.login(self.make_user())
        with mock.patch("quiz.views.mark_attended", side_effect=RuntimeError("boom")):
            response = self.client.post(reverse("quiz_start", args=[quiz.pk]))
        self.assertRedirects(response, reverse("quiz_take", args=[quiz.pk]))
        self.assertEqual(QuizEntry.objects.count(), 1)
        self.assertEqual(Attempt.objects.count(), 1)
        self.assertEqual(Attendance.objects.count(), 0)

    def test_a_database_error_in_attendance_cannot_stop_a_quiz(self):
        from django.db import DatabaseError

        quiz = self.make_quiz("live")
        self.login(self.make_user())
        with mock.patch.object(
            Attendance.objects, "get_or_create", side_effect=DatabaseError("down")
        ):
            response = self.client.post(reverse("quiz_start", args=[quiz.pk]))
        self.assertRedirects(response, reverse("quiz_take", args=[quiz.pk]))
        self.assertEqual(Attempt.objects.count(), 1)


# --------------------------------------------------------------------------- nothing leaks


class SecrecyTests(CheckinBase):
    def test_no_secret_or_code_on_any_public_page(self):
        self.login(self.make_user())
        for mode in (QR, ROTATING):
            event = self.make_event(mode, slug=f"e-{mode}", is_featured=True)
            self.make_quiz("live", workshop=event, title=f"Quiz {mode}")
            window = checkin_window_seconds()
            codes = [event.checkin_secret, event.current_code()]
            if mode == ROTATING:
                codes += [
                    event.current_code(self.now + seconds(window * i)) for i in (-2, -1, 1, 2)
                ]
            pages = [
                self.page(event), reverse("events"), reverse("home"), reverse("workshops"),
                reverse("workshop_leaderboard", args=[event.slug]),
            ]

            def check(stage):
                for url in pages:
                    html = self.client.get(url).content.decode()
                    for code in codes:
                        with self.subTest(mode=mode, stage=stage, url=url):
                            self.assertNotIn(code, html)

            check("before")
            landed = self.client.get(self.scan_url(event), follow=True).content.decode()
            for code in codes:
                self.assertNotIn(code, landed)
            check("checked in")
        self.assertEqual(Attendance.objects.count(), 2)

    def test_no_email_address_in_the_block(self):
        event = self.make_event(OPEN)
        self.login(self.make_user("private@example.com", "Asha"))
        html = self.press(event, follow=True).content.decode()
        self.assertNotIn("private@example.com", html)


# --------------------------------------------------------------------------- organiser


class AdminBase(CheckinBase):
    def setUp(self):
        super().setUp()
        self.staff = self.make_staff()
        self.login(self.staff)

    def admin_url(self, name, event):
        return reverse(f"admin:quiz_workshop_{name}", args=[event.pk])


class QrPageTests(AdminBase):
    NAMES = ["checkin_qr_detail", "checkin_code", "new_code_detail", "attendance_detail",
             "attendance_csv_detail"]

    def test_students_and_anonymous_are_sent_to_the_admin_login(self):
        event = self.make_event(ROTATING)
        secret = event.checkin_secret
        urls = [self.admin_url(n, event) for n in self.NAMES]
        urls += [reverse("admin:quiz_attendance_changelist"), reverse("admin:quiz_attendance_add")]
        self.client.logout()
        for user in [None, self.make_user()]:
            if user:
                self.login(user)
            for url in urls:
                for method in ("get", "post"):
                    with self.subTest(user=user, url=url, method=method):
                        response = getattr(self.client, method)(url, {"confirm": "yes"})
                        self.assertEqual(response.status_code, 302)
                        self.assertIn("/admin/login/", response["Location"])
                        self.assertNotIn(b"svg", response.content)
        self.assertEqual(Workshop.objects.get(pk=event.pk).checkin_secret, secret)

    def test_staff_without_permissions_are_refused(self):
        event = self.make_event(ROTATING)
        self.login(self.make_user("helper@example.com", is_staff=True))
        for name in ["checkin_qr_detail", "checkin_code", "new_code_detail"]:
            self.assertEqual(self.client.get(self.admin_url(name, event)).status_code, 403, name)

    def test_printed_mode_shows_a_printable_code_for_the_full_address(self):
        event = self.make_event(QR)
        with mock.patch("quiz.staff_views.qr_svg", side_effect=lambda text: f"QR[{text}]"):
            response = self.client.get(self.admin_url("checkin_qr_detail", event))
        expected = f"http://testserver/check-in/{event.slug}/?c={event.current_code()}"
        self.assertContains(response, f"QR[{expected}]")
        self.assertContains(response, "Scan to check in")
        self.assertContains(response, event.name)
        self.assertContains(response, "window.print()")
        self.assertContains(response, "@media print")
        self.assertNotContains(response, "data-url=")  # nothing to refresh

    def test_the_address_is_https_behind_a_secure_request(self):
        event = self.make_event(QR)
        with mock.patch("quiz.staff_views.qr_svg", side_effect=lambda text: f"QR[{text}]"):
            response = self.client.get(self.admin_url("checkin_qr_detail", event), secure=True)
        self.assertContains(response, f"QR[https://testserver/check-in/{event.slug}/?c=")

    def test_the_real_code_is_inline_svg(self):
        event = self.make_event(QR)
        response = self.client.get(self.admin_url("checkin_qr_detail", event))
        html = response.content.decode()
        self.assertIn("<svg", html)
        self.assertIn("viewBox", html)
        self.assertNotIn(event.checkin_secret, html)

    def test_changing_mode_page_refreshes_from_the_json_endpoint(self):
        event = self.make_event(ROTATING)
        mark_attended(self.make_user(), event, Attendance.CHECKIN)
        response = self.client.get(self.admin_url("checkin_qr_detail", event))
        self.assertContains(response, f'data-url="{self.admin_url("checkin_code", event)}"')
        self.assertContains(response, "1 checked in today")
        self.assertContains(response, "Reconnecting")
        self.assertContains(response, "<svg")

    def test_json_endpoint_gives_a_code_that_works_right_now(self):
        event = self.make_event(ROTATING)
        mark_attended(self.make_user(), event, Attendance.CHECKIN)
        with mock.patch("quiz.staff_views.qr_svg", side_effect=lambda text: text):
            response = self.client.get(self.admin_url("checkin_code", event))
        self.assertEqual(response["Content-Type"], "application/json")
        self.assertIn("no-store", response["Cache-Control"])
        data = json.loads(response.content)
        address = urlparse(data["svg"])
        self.assertEqual((address.netloc, address.path), ("testserver", f"/check-in/{event.slug}/"))
        code = parse_qs(address.query)["c"][0]
        self.assertTrue(event.code_is_valid(code))
        self.assertTrue(1 <= data["seconds_left"] <= data["window"])
        self.assertEqual(data["count_label"], "1 checked in today")
        self.assertEqual(data["window"], checkin_window_seconds())
        # A student scanning exactly that address is checked in.
        student = self.client_class()
        student.force_login(self.make_user("b@example.com"))
        student.get(data["svg"])
        self.assertEqual(Attendance.objects.count(), 2)
        real = json.loads(self.client.get(self.admin_url("checkin_code", event)).content)
        self.assertTrue(real["svg"].startswith("<svg"))

    @override_settings(CHECKIN_ROTATE_SECONDS=45)
    def test_the_screen_follows_the_rotation_setting(self):
        event = self.make_event(ROTATING)
        data = json.loads(self.client.get(self.admin_url("checkin_code", event)).content)
        self.assertEqual(data["window"], 45)
        self.assertTrue(1 <= data["seconds_left"] <= 45)
        response = self.client.get(self.admin_url("checkin_qr_detail", event))
        self.assertContains(response, "changes every 45 seconds")

    def test_json_endpoint_asks_for_a_reload_when_the_mode_changed(self):
        event = self.make_event(QR)
        data = json.loads(self.client.get(self.admin_url("checkin_code", event)).content)
        self.assertEqual(data, {"reload": True})
        self.assertEqual(self.client.get("/admin/quiz/workshop/abc/checkin-code/").status_code, 404)

    def test_open_and_off_explain_that_no_code_is_needed(self):
        for mode, text in [(OPEN, "No QR code is needed"), (OFF, "switched off")]:
            event = self.make_event(mode, slug=f"e-{mode}")
            response = self.client.get(self.admin_url("checkin_qr_detail", event))
            self.assertContains(response, text)
            self.assertContains(response, self.admin_url("change", event) + "#id_checkin_mode")
            self.assertNotContains(response, "<svg")

    def test_new_code_needs_a_post_and_kills_the_old_code(self):
        event = self.make_event(QR)
        old_secret, old_code = event.checkin_secret, event.current_code()
        url = self.admin_url("new_code_detail", event)
        response = self.client.get(url)
        self.assertContains(response, "Every QR code printed so far stops working")
        self.assertEqual(self.client.post(url).status_code, 200)  # no confirmation: asks again
        self.assertEqual(Workshop.objects.get(pk=event.pk).checkin_secret, old_secret)
        response = self.client.post(url, {"confirm": "yes"})
        self.assertRedirects(response, self.admin_url("checkin_qr_detail", event))
        event.refresh_from_db()
        self.assertNotEqual(event.checkin_secret, old_secret)
        self.assertFalse(event.code_is_valid(old_code))
        self.assertTrue(event.code_is_valid(event.current_code()))
        student = self.client_class()
        student.force_login(self.make_user())
        response = student.get(self.scan_url(event, old_code), follow=True)
        self.assertEqual(response.context["checkin"]["state"], "scan")
        self.assertEqual(Attendance.objects.count(), 0)

    def test_workshop_form_has_the_setting_and_the_buttons(self):
        event = self.make_event(QR)
        mark_attended(self.make_user(), event, Attendance.CHECKIN)
        response = self.client.get(self.admin_url("change", event))
        self.assertContains(response, "Check-in and attendance")
        self.assertContains(response, 'name="checkin_mode"')
        self.assertContains(response, "Changing QR code on a screen")
        self.assertContains(response, self.admin_url("checkin_qr_detail", event))
        self.assertContains(response, "1 student attended in all, 1 recorded today")
        self.assertNotContains(response, event.checkin_secret)
        self.assertNotContains(response, "checkin_secret")


class SettingTests(AdminBase):
    def test_organiser_changes_the_mode_on_the_form(self):
        from ..admin import WorkshopAdmin
        from django.contrib import admin as django_admin

        event = self.make_event(OFF)
        secret = event.checkin_secret
        request = self.client.get(self.admin_url("change", event)).wsgi_request
        request.user = self.staff
        form_class = WorkshopAdmin(Workshop, django_admin.site).get_form(request, event)
        self.assertNotIn("checkin_secret", form_class.base_fields)
        data = {
            "name": event.name, "slug": event.slug, "kind": event.kind,
            "starts_on": event.starts_on.isoformat(), "is_active": "on",
        }
        form = form_class({**data, "checkin_mode": ROTATING}, instance=event)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        event.refresh_from_db()
        self.assertEqual((event.checkin_mode, event.checkin_secret), (ROTATING, secret))
        form = form_class(data, instance=event)  # left out: stays as it is
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().checkin_mode, ROTATING)
        self.assertFalse(form_class({**data, "checkin_mode": "nope"}, instance=event).is_valid())


class AttendanceAdminTests(AdminBase):
    def test_list_shows_who_when_and_how(self):
        event = self.make_event(OPEN)
        mark_attended(self.make_user("a@example.com", "Asha"), event, Attendance.CHECKIN)
        mark_attended(self.make_user("b@example.com", "Bikash"), self.workshop, Attendance.QUIZ)
        response = self.client.get(reverse("admin:quiz_attendance_changelist"))
        for text in ["Asha", "a@example.com", "Stall Day", "Checked in", "Took part in a quiz"]:
            self.assertContains(response, text)
        only = self.client.get(
            reverse("admin:quiz_attendance_changelist") + f"?workshop__id__exact={event.pk}"
        )
        self.assertContains(only, "Asha")
        self.assertNotContains(only, "Bikash")
        found = self.client.get(reverse("admin:quiz_attendance_changelist") + "?q=bikash")
        self.assertContains(found, "b@example.com")
        self.assertNotContains(found, "a@example.com")
        by_source = self.client.get(
            reverse("admin:quiz_attendance_changelist") + "?source__exact=quiz"
        )
        self.assertNotContains(by_source, "Asha")

    def test_list_does_not_query_per_row(self):
        event = self.make_event(OPEN)

        def count():
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(
                    self.client.get(reverse("admin:quiz_attendance_changelist")).status_code, 200
                )
            return len(ctx)

        mark_attended(self.make_user("first@example.com"), event, Attendance.CHECKIN)
        before = count()
        for i in range(12):
            mark_attended(self.make_user(f"s{i}@example.com"), event, Attendance.CHECKIN)
        self.assertEqual(count(), before)

    def test_organiser_adds_a_latecomer_by_hand(self):
        event = self.make_event(QR)
        student = self.make_user()
        url = reverse("admin:quiz_attendance_add")
        self.assertContains(self.client.get(url), "admin-autocomplete")
        data = {"user": student.pk, "workshop": event.pk, "day": timezone.localdate().isoformat()}
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302)
        row = Attendance.objects.get()
        self.assertEqual((row.user, row.workshop, row.source), (student, event, "staff"))
        # The student now sees that they are checked in.
        self.login(student)
        self.assertEqual(self.state(event), "done")
        self.login(self.staff)
        again = self.client.post(url, data)  # the same day twice: a form error, not a crash
        self.assertEqual(again.status_code, 200)
        self.assertEqual(Attendance.objects.count(), 1)
        staff_row = self.client.post(url, {**data, "user": self.staff.pk})
        self.assertContains(staff_row, "Staff accounts are not counted")
        self.assertEqual(Attendance.objects.count(), 1)

    def test_a_record_can_be_deleted_but_not_rewritten(self):
        event = self.make_event(OPEN)
        row = mark_attended(self.make_user(), event, Attendance.CHECKIN)
        url = reverse("admin:quiz_attendance_change", args=[row.pk])
        self.assertNotContains(self.client.get(url), 'name="day"')
        self.client.post(reverse("admin:quiz_attendance_delete", args=[row.pk]), {"post": "yes"})
        self.assertEqual(Attendance.objects.count(), 0)

    def test_csv_contents(self):
        event = self.make_event(QR)
        asha = self.make_user("asha@example.com", "=Asha")  # a name that looks like a formula
        mark_attended(asha, event, Attendance.CHECKIN)
        mark_attended(self.make_user("b@example.com", "Bikash"), event, Attendance.QUIZ)
        Attendance.objects.create(  # a row for an account that became staff later
            user=self.staff, workshop=event, day=timezone.localdate(), source="staff"
        )
        mark_attended(self.make_user("c@example.com", "Chandra"), self.workshop, Attendance.QUIZ)
        response = self.client.get(self.admin_url("attendance_csv_detail", event))
        self.assertEqual(response["Content-Type"], "text/csv; charset=utf-8")
        self.assertIn("stall-day-attendance.csv", response["Content-Disposition"])
        self.assertTrue(response.content.decode("utf-8").startswith(BOM))
        rows = rows_of(response)
        self.assertEqual(
            rows[0],
            ["Programme", "Day", "Name", "Email", "Phone", "Recorded at (Nepal time)", "How"],
        )
        today = timezone.localdate().isoformat()
        self.assertEqual(
            [r[:4] + r[6:] for r in rows[1:]],
            [
                ["Stall Day", today, "'=Asha", "asha@example.com", "Checked in"],
                ["Stall Day", today, "Bikash", "b@example.com", "Took part in a quiz"],
            ],
        )
        text = response.content.decode("utf-8")
        for hidden in [event.checkin_secret, event.current_code(), self.staff.email, "Chandra"]:
            self.assertNotIn(hidden, text)

    def test_changelist_action_exports_the_ticked_rows(self):
        event = self.make_event(OPEN)
        keep = mark_attended(self.make_user("a@example.com", "Asha"), event, Attendance.CHECKIN)
        mark_attended(self.make_user("b@example.com", "Bikash"), event, Attendance.CHECKIN)
        response = self.client.post(
            reverse("admin:quiz_attendance_changelist"),
            {"action": "export_csv", "_selected_action": [keep.pk]},
        )
        rows = rows_of(response)
        self.assertEqual([r[2] for r in rows[1:]], ["Asha"])

    def test_sidebar_has_attendance_under_results_and_people(self):
        from ..admin_site import navigation

        request = self.client.get(reverse("admin:index")).wsgi_request
        group = next(g for g in navigation(request) if g.get("title") == "Results and people")
        self.assertIn(
            ("Attendance", reverse("admin:quiz_attendance_changelist")),
            [(i["title"], i["link"]) for i in group["items"]],
        )


class CountsTests(AdminBase):
    def test_dashboard_says_how_many_checked_in_today(self):
        event = self.make_event(ROTATING)
        for i in range(3):
            mark_attended(self.make_user(f"s{i}@example.com"), event, Attendance.CHECKIN)
        mark_attended(
            self.make_user("y@example.com"), event, Attendance.CHECKIN,
            day=timezone.localdate() - timedelta(days=1),
        )
        Attendance.objects.create(user=self.staff, workshop=event, day=timezone.localdate())
        data = dashboard_today()
        by_slug = {w.slug: w for w in data["workshops"]}
        self.assertTrue(by_slug[event.slug].checkin_on)
        self.assertEqual(by_slug[event.slug].n_checked_in, 3)
        self.assertFalse(by_slug[self.workshop.slug].checkin_on)
        response = self.client.get(reverse("admin:index"))
        self.assertContains(response, "3 checked in today")
        self.assertContains(response, self.admin_url("checkin_qr_detail", event))
        self.assertEqual(checked_in_counts([event, self.workshop]), {event.pk: 3, self.workshop.pk: 0})

    def test_dashboard_query_count_does_not_grow_with_check_ins(self):
        def count():
            with CaptureQueriesContext(connection) as ctx:
                dashboard_today()
            return len(ctx)

        without = count()
        events = [self.make_event(OPEN, slug=f"e{i}", name=f"E{i}") for i in range(2)]
        mark_attended(self.make_user("first@example.com"), events[0], Attendance.CHECKIN)
        before = count()
        self.assertEqual(before, without + 1)
        for i in range(4):
            event = self.make_event(QR, slug=f"more{i}", name=f"More {i}")
            for s in range(5):
                mark_attended(self.make_user(f"s{i}{s}@example.com"), event, Attendance.CHECKIN)
        self.assertEqual(count(), before)

    def test_workshop_list_counts_students_who_attended_in_one_query(self):
        today = timezone.localdate()
        event = self.make_event(OPEN, days_from_now=-1, ends_on=today)
        both_days = self.make_user("both@example.com")
        mark_attended(both_days, event, Attendance.CHECKIN, day=today - timedelta(days=1))
        mark_attended(both_days, event, Attendance.CHECKIN)
        mark_attended(self.make_user("one@example.com"), event, Attendance.CHECKIN)
        Attendance.objects.create(user=self.staff, workshop=event, day=today)
        self.make_quiz("live", workshop=event)
        self.make_quiz("closed", workshop=event, title="Second")
        url = reverse("admin:quiz_workshop_changelist")

        def count():
            with CaptureQueriesContext(connection) as ctx:
                response = self.client.get(url)
            return len(ctx), response

        before, response = count()
        row = next(w for w in response.context["cl"].result_list if w.pk == event.pk)
        self.assertEqual((row.n_attended, row.n_quizzes), (2, 2))  # students, not student-days
        for i in range(5):
            other = self.make_event(OPEN, slug=f"x{i}", name=f"X{i}")
            mark_attended(self.make_user(f"x{i}@example.com"), other, Attendance.CHECKIN)
        after, _ = count()
        self.assertEqual(after, before)

    def test_duplicate_copies_the_mode_with_a_new_secret_and_no_attendance(self):
        event = self.make_event(ROTATING)
        mark_attended(self.make_user(), event, Attendance.CHECKIN)
        copy = duplicate_workshop(event)
        self.assertEqual(copy.checkin_mode, ROTATING)
        self.assertEqual(len(copy.checkin_secret), 32)
        self.assertNotEqual(copy.checkin_secret, event.checkin_secret)
        self.assertFalse(copy.code_is_valid(event.current_code()))
        self.assertEqual(copy.attendances.count(), 0)
        self.assertEqual(event.attendances.count(), 1)


class NavbarLoginAfterScanTests(TestCase):
    """Scan logged out, then use the navbar's Log in / Sign up (no ?next=): still checked in."""

    def setUp(self):
        from django.utils import timezone
        from ..models import Workshop
        self.event = Workshop.objects.create(
            name="Stall", slug="stall", kind="event", starts_on=timezone.localdate(), checkin_mode="qr"
        )

    def scan(self):
        return self.client.get(f"/check-in/stall/?c={self.event.current_code()}")

    def test_signup_from_the_navbar_finishes_the_check_in(self):
        from ..models import Attendance
        self.scan()
        self.client.post("/signup/", {"full_name": "A B", "email": "nav@example.com", "phone": next_phone(), "password": "secret123"})
        self.assertEqual(Attendance.objects.filter(user__username="nav@example.com", workshop=self.event).count(), 1)

    def test_login_from_the_navbar_finishes_the_check_in(self):
        from django.contrib.auth import get_user_model
        from ..models import Attendance
        get_user_model().objects.create_user(username="old@example.com", email="old@example.com", password="secret123")
        self.scan()
        self.client.post("/login/", {"username": "old@example.com", "password": "secret123"})
        self.assertEqual(Attendance.objects.filter(user__username="old@example.com", workshop=self.event).count(), 1)

    def test_login_without_a_scan_records_nothing(self):
        from django.contrib.auth import get_user_model
        from ..models import Attendance
        get_user_model().objects.create_user(username="old@example.com", email="old@example.com", password="secret123")
        self.client.post("/login/", {"username": "old@example.com", "password": "secret123"})
        self.assertEqual(Attendance.objects.count(), 0)
