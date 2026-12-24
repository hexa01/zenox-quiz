"""“Activities need check-in”: today's check-in unlocks starting and entering quizzes.

Everyone can still see the programme page, the quiz pages and the leaderboards.
The lock is an extra refusal in quiz_start and quiz_enter, never a new way in.
Assertions are on database effects and on the context, not on template wording.
"""
from datetime import timedelta
from unittest import mock

from django.contrib import admin as django_admin
from django.core.exceptions import ValidationError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from .. import staff_views, views
from ..admin import WorkshopAdmin, duplicate_workshop
from ..admin_site import today as dashboard_today
from ..models import Attempt, Attendance, QuizEntry, Workshop, attended_today_ids
from .test_checkin import OFF, OPEN, QR, ROTATING, CheckinBase
from .base import SECRET, minutes

REQUIRED = "Check in at the Zenox stall to play."


class GateBase(CheckinBase):
    def gated(self, mode=QR, **kw):
        return self.make_event(mode, activities_need_checkin=True, **kw)

    def start(self, quiz, follow=False):
        return self.client.post(reverse("quiz_start", args=[quiz.pk]), follow=follow)

    def enter(self, quiz, follow=False):
        return self.client.post(reverse("quiz_enter", args=[quiz.pk]), follow=follow)

    def check_in(self, user, event, day=None):
        return Attendance.objects.create(
            user=user, workshop=event, day=day or timezone.localdate()
        )

    def scan(self, event, code=None, client=None, follow=False):
        return (client or self.client).get(self.scan_url(event, code), follow=follow)

    def assert_refused(self, response, event):
        """Sent to the programme page with the one message."""
        self.assertRedirects(response, event.get_absolute_url())
        self.assertEqual(self.said(response), [REQUIRED])


# --------------------------------------------------------------------------- model


class SettingTests(GateBase):
    def test_off_by_default(self):
        self.assertFalse(self.workshop.activities_need_checkin)
        self.assertFalse(self.make_event(QR).activities_need_checkin)
        self.assertFalse(Workshop._meta.get_field("activities_need_checkin").default)

    def test_message_constant(self):
        self.assertEqual(views.CHECKIN_REQUIRED, REQUIRED)

    def test_cannot_be_on_while_check_in_is_off(self):
        event = self.make_event(OFF)
        event.activities_need_checkin = True
        with self.assertRaises(ValidationError) as caught:
            event.full_clean()
        self.assertEqual(
            caught.exception.message_dict, {"activities_need_checkin": ["Choose a check-in mode first."]}
        )
        for mode in (OPEN, QR, ROTATING):
            event.checkin_mode = mode
            event.full_clean()
        event.checkin_mode, event.activities_need_checkin = OFF, False
        event.full_clean()

    def test_is_locked_for(self):
        from django.contrib.auth.models import AnonymousUser

        event, student, staff = self.gated(), self.make_user(), self.make_staff()
        self.assertTrue(event.is_locked_for(AnonymousUser()))
        self.assertTrue(event.is_locked_for(student))
        self.assertFalse(event.is_locked_for(staff))
        self.assertFalse(event.is_locked_for(student, attended_today=True))
        self.assertTrue(event.is_locked_for(student, attended_today=False))
        self.check_in(student, event)
        self.assertFalse(event.is_locked_for(student))
        with self.assertNumQueries(0):  # the caller already knows
            event.is_locked_for(student, attended_today=True)
            event.is_locked_for(staff)
            event.is_locked_for(AnonymousUser())
        plain = self.make_event(QR, slug="plain")
        with self.assertNumQueries(0):
            self.assertFalse(plain.is_locked_for(student))
            self.assertFalse(plain.is_locked_for(AnonymousUser()))

    def test_attended_today_ids_is_one_query(self):
        from django.contrib.auth.models import AnonymousUser

        student = self.make_user()
        a, b, c = (self.gated(slug=f"e{i}") for i in range(3))
        self.check_in(student, a)
        self.check_in(student, b, timezone.localdate() - timedelta(days=1))
        with self.assertNumQueries(1):
            self.assertEqual(attended_today_ids(student, [a, b, c]), {a.pk})
        with self.assertNumQueries(0):
            self.assertEqual(attended_today_ids(AnonymousUser(), [a, b]), set())
            self.assertEqual(attended_today_ids(student, []), set())


# --------------------------------------------------------------------------- the gate


class StartTests(GateBase):
    def test_start_is_refused_when_not_checked_in(self):
        event = self.gated()
        quiz = self.make_quiz("live", workshop=event)
        self.login(self.make_user())
        response = self.start(quiz, follow=True)
        self.assert_refused(response, event)
        self.assertEqual(Attempt.objects.count(), 0)
        self.assertEqual(QuizEntry.objects.count(), 0)
        self.assertEqual(Attendance.objects.count(), 0)

    def test_start_with_open_entry_creates_no_entry_when_locked(self):
        event = self.gated()
        quiz = self.make_quiz("live", workshop=event, entry_opens_at=self.now - minutes(1))
        self.login(self.make_user())
        self.assert_refused(self.start(quiz, follow=True), event)
        self.assertEqual((Attempt.objects.count(), QuizEntry.objects.count()), (0, 0))

    def test_an_entry_made_earlier_does_not_unlock(self):
        event = self.gated()
        quiz = self.make_quiz("live", workshop=event, entry_opens_at=self.now - minutes(1))
        student = self.make_user()
        QuizEntry.objects.create(user=student, quiz=quiz)
        self.login(student)
        self.assert_refused(self.start(quiz, follow=True), event)
        self.assertEqual(Attempt.objects.count(), 0)

    def test_enter_is_refused_when_not_checked_in(self):
        event = self.gated()
        quiz = self.make_quiz("upcoming", workshop=event, entry_opens_at=self.now - minutes(1))
        self.login(self.make_user())
        self.assert_refused(self.enter(quiz, follow=True), event)
        self.assertEqual(QuizEntry.objects.count(), 0)
        self.assertEqual(Attendance.objects.count(), 0)

    def test_a_workshop_is_sent_to_its_own_page(self):
        self.workshop.checkin_mode, self.workshop.activities_need_checkin = OPEN, True
        self.workshop.save()
        quiz = self.make_quiz("live")
        self.login(self.make_user())
        response = self.start(quiz)
        self.assertRedirects(
            response, reverse("workshop_detail", args=[self.workshop.slug]),
            fetch_redirect_response=False,
        )
        self.assertEqual(Attempt.objects.count(), 0)

    def test_get_does_not_start_and_does_not_complain(self):
        event = self.gated()
        quiz = self.make_quiz("live", workshop=event)
        self.login(self.make_user())
        response = self.client.get(reverse("quiz_start", args=[quiz.pk]))
        self.assertRedirects(response, reverse("quiz_detail", args=[quiz.pk]))
        self.assertEqual(Attempt.objects.count(), 0)

    def test_allowed_after_a_real_check_in_in_every_mode(self):
        for mode in (OPEN, QR, ROTATING):
            with self.subTest(mode=mode):
                event = self.gated(mode, slug=f"gate-{mode}")
                quiz = self.make_quiz("live", workshop=event, title=f"Quiz {mode}")
                student = self.make_user(f"{mode}@example.com")
                self.login(student)
                self.assert_refused(self.start(quiz, follow=True), event)
                if mode == OPEN:
                    self.press(event)
                else:
                    self.scan(event)
                row = Attendance.objects.get(user=student, workshop=event)
                self.assertEqual((row.day, row.source), (timezone.localdate(), "checkin"))
                page = self.client.get(self.page(event))
                self.assertFalse(page.context["locked"])
                self.assertRedirects(self.start(quiz), reverse("quiz_take", args=[quiz.pk]))
                self.assertTrue(Attempt.objects.filter(user=student, quiz=quiz).exists())

    def test_scan_before_login_unlocks_on_return(self):
        event = self.gated(ROTATING)
        quiz = self.make_quiz("live", workshop=event)
        student = self.make_user()
        self.scan(event)  # logged out: a session pass
        self.client.force_login(student)
        page = self.client.get(self.page(event))  # the page finishes the check-in
        self.assertFalse(page.context["locked"])
        self.assertEqual(page.context["checkin"]["state"], "done")
        self.assertRedirects(self.start(quiz), reverse("quiz_take", args=[quiz.pk]))

    def test_enter_allowed_after_check_in(self):
        event = self.gated()
        quiz = self.make_quiz("upcoming", workshop=event, entry_opens_at=self.now - minutes(1))
        student = self.make_user()
        self.login(student)
        self.scan(event)
        self.assertRedirects(self.enter(quiz), reverse("quiz_detail", args=[quiz.pk]))
        self.assertTrue(QuizEntry.objects.filter(user=student, quiz=quiz).exists())

    def test_staff_are_never_locked(self):
        event = self.gated()
        quiz = self.make_quiz("live", workshop=event)
        waiting = self.make_quiz(
            "upcoming", workshop=event, title="Later", entry_opens_at=self.now - minutes(1)
        )
        staff = self.make_staff()
        self.login(staff)
        self.assertRedirects(self.start(quiz), reverse("quiz_take", args=[quiz.pk]))
        self.assertTrue(Attempt.objects.filter(user=staff, quiz=quiz).exists())
        self.enter(waiting)
        self.assertTrue(QuizEntry.objects.filter(user=staff, quiz=waiting).exists())
        self.assertEqual(Attendance.objects.count(), 0)  # and never counted

    def test_anonymous_post_goes_to_login(self):
        event = self.gated()
        quiz = self.make_quiz("live", workshop=event, entry_opens_at=self.now - minutes(1))
        for name in ("quiz_start", "quiz_enter"):
            url = reverse(name, args=[quiz.pk])
            response = self.client.post(url)
            self.assertRedirects(
                response, f"{reverse('login')}?next={url}", fetch_redirect_response=False
            )
        self.assertEqual((Attempt.objects.count(), QuizEntry.objects.count()), (0, 0))

    def test_setting_off_changes_nothing(self):
        event = self.make_event(QR)
        quiz = self.make_quiz("live", workshop=event)
        self.login(self.make_user())
        self.assertRedirects(self.start(quiz), reverse("quiz_take", args=[quiz.pk]))

    def test_hidden_quiz_is_still_404_before_the_lock(self):
        event = self.gated()
        quiz = self.make_quiz("draft", workshop=event)
        self.login(self.make_user())
        self.assertEqual(self.start(quiz).status_code, 404)
        self.assertEqual(self.enter(quiz).status_code, 404)

    def test_check_in_for_another_programme_does_not_unlock(self):
        event, other = self.gated(), self.gated(slug="other")
        quiz = self.make_quiz("live", workshop=event)
        student = self.make_user()
        self.check_in(student, other)
        self.login(student)
        self.assert_refused(self.start(quiz, follow=True), event)

    def test_not_open_today_is_simply_locked(self):
        """Before the first day nobody can check in, so nobody can start."""
        event = self.gated(days_from_now=1)
        quiz = self.make_quiz("live", workshop=event)
        self.login(self.make_user())
        self.scan(event, follow=True)  # "Check-in opens on ...": nothing recorded
        self.assertEqual(Attendance.objects.count(), 0)
        self.assert_refused(self.start(quiz, follow=True), event)
        self.assertTrue(self.client.get(self.page(event)).context["locked"])


class EntryRulesStillApplyTests(GateBase):
    def test_entry_over_still_refuses_after_checking_in(self):
        event = self.gated()
        quiz = self.make_quiz(
            "live", workshop=event, entry_opens_at=self.now - minutes(30), entry_minutes=5
        )
        student = self.make_user()
        self.login(student)
        self.assert_refused(self.start(quiz, follow=True), event)  # the lock comes first
        self.scan(event)
        response = self.start(quiz, follow=True)
        self.assertRedirects(response, reverse("quiz_detail", args=[quiz.pk]))
        self.assertIn(views.ENTRY_OVER, self.said(response))
        self.assertEqual((Attempt.objects.count(), QuizEntry.objects.count()), (0, 0))
        response = self.enter(quiz, follow=True)
        self.assertIn(views.ENTRY_OVER, self.said(response))
        self.assertEqual(QuizEntry.objects.count(), 0)

    def test_entry_not_open_still_refuses_after_checking_in(self):
        event = self.gated()
        quiz = self.make_quiz("upcoming", workshop=event, entry_opens_at=self.now + minutes(10))
        self.login(self.make_user())
        self.scan(event)
        response = self.enter(quiz, follow=True)
        self.assertIn(views.ENTRY_NOT_OPEN, self.said(response))
        self.assertEqual(QuizEntry.objects.count(), 0)

    def test_a_quiz_that_is_not_live_cannot_be_started_after_checking_in(self):
        event = self.gated()
        closed = self.make_quiz("closed", workshop=event)
        upcoming = self.make_quiz("upcoming", workshop=event, title="Later")
        self.login(self.make_user())
        self.scan(event)
        for quiz in (closed, upcoming):
            self.assertRedirects(self.start(quiz), reverse("quiz_detail", args=[quiz.pk]))
        self.assertEqual(Attempt.objects.count(), 0)


class ExistingAttemptTests(GateBase):
    """Whoever has an attempt can finish it, whatever the setting says now."""

    def setUp(self):
        super().setUp()
        self.event = self.make_event(QR)  # the setting is still off
        self.quiz = self.make_quiz("live", workshop=self.event)
        self.student = self.make_user()
        self.login(self.student)

    def finish(self):
        """Take, autosave, submit and review; returns the attempt."""
        quiz = self.quiz
        question = quiz.questions.first()
        take = self.client.get(reverse("quiz_take", args=[quiz.pk]))
        self.assertEqual(take.status_code, 200)
        self.assertNotContains(take, SECRET)
        saved = self.save(quiz, question.pk, self.right(question).pk)
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(saved.json(), {"ok": True})
        response = self.client.post(reverse("quiz_submit", args=[quiz.pk]))
        self.assertRedirects(response, reverse("quiz_review", args=[quiz.pk]))
        attempt = Attempt.objects.get(user=self.student, quiz=quiz)
        self.assertTrue(attempt.is_submitted)
        self.assertEqual(attempt.score, 1)
        review = self.client.get(reverse("quiz_review", args=[quiz.pk]))
        self.assertEqual(review.status_code, 200)
        self.assertNotContains(review, SECRET)  # still live: no answer key
        return attempt

    def switch_on(self):
        Workshop.objects.filter(pk=self.event.pk).update(activities_need_checkin=True)
        self.event.refresh_from_db()

    def test_started_before_the_setting_was_switched_on(self):
        self.assertRedirects(self.start(self.quiz), reverse("quiz_take", args=[self.quiz.pk]))
        Attendance.objects.all().delete()  # taking part counted while the setting was off
        self.switch_on()
        self.assertTrue(self.event.is_locked_for(self.student))
        # Start again ("Continue") goes back into the same attempt, not to the stall.
        self.assertRedirects(self.start(self.quiz), reverse("quiz_take", args=[self.quiz.pk]))
        self.assertEqual(Attempt.objects.count(), 1)
        self.finish()
        self.assertEqual(Attendance.objects.count(), 0)

    def test_attempt_carried_over_midnight_can_be_finished(self):
        self.switch_on()
        yesterday = timezone.localdate() - timedelta(days=1)
        Workshop.objects.filter(pk=self.event.pk).update(
            starts_on=yesterday, ends_on=yesterday + timedelta(days=1)
        )
        self.check_in(self.student, self.event, yesterday)
        self.attempt(self.student, self.quiz)
        self.assertTrue(self.event.is_locked_for(self.student))  # today is a new day
        self.finish()

    def test_a_second_quiz_still_needs_the_check_in(self):
        self.attempt(self.student, self.quiz)
        self.switch_on()
        other = self.make_quiz("live", workshop=self.event, title="Second")
        self.assert_refused(self.start(other, follow=True), self.event)
        self.assertEqual(Attempt.objects.count(), 1)


class MultiDayTests(GateBase):
    def test_yesterdays_check_in_does_not_unlock_today(self):
        today = timezone.localdate()
        event = self.gated(starts_on=today - timedelta(days=1), ends_on=today + timedelta(days=1))
        quiz = self.make_quiz("live", workshop=event, day=2)
        student = self.make_user()
        self.check_in(student, event, today - timedelta(days=1))
        self.login(student)
        self.assertTrue(self.client.get(self.page(event)).context["locked"])
        self.assert_refused(self.start(quiz, follow=True), event)
        self.assertEqual(Attempt.objects.count(), 0)
        self.scan(event)
        self.assertEqual(Attendance.objects.filter(user=student).count(), 2)
        self.assertRedirects(self.start(quiz), reverse("quiz_take", args=[quiz.pk]))

    def test_todays_check_in_is_gone_tomorrow(self):
        today = timezone.localdate()
        event = self.gated(ends_on=today + timedelta(days=1))
        quiz = self.make_quiz("live", workshop=event)
        student = self.make_user()
        self.login(student)
        self.scan(event)
        self.assertFalse(event.is_locked_for(student))
        with mock.patch("django.utils.timezone.localdate", return_value=today + timedelta(days=1)):
            self.assertTrue(event.is_locked_for(student))
            self.assertTrue(self.client.get(self.page(event)).context["locked"])
            self.assert_refused(self.start(quiz, follow=True), event)
        self.assertEqual(Attempt.objects.count(), 0)


class TookPartTests(GateBase):
    def test_does_not_mark_attendance_when_the_setting_is_on(self):
        event = self.gated()
        quiz = self.make_quiz("live", workshop=event)
        student = self.make_user()
        views._took_part(student, quiz)
        self.assertEqual(Attendance.objects.count(), 0)

    def test_marks_attendance_when_the_setting_is_off(self):
        event = self.make_event(QR)
        quiz = self.make_quiz("live", workshop=event)
        student = self.make_user()
        views._took_part(student, quiz)
        row = Attendance.objects.get()
        self.assertEqual((row.user, row.workshop, row.source), (student, event, "quiz"))

    def test_starting_after_a_check_in_keeps_the_check_in_row(self):
        event = self.gated(OPEN)
        quiz = self.make_quiz("live", workshop=event, entry_opens_at=self.now - minutes(1))
        self.login(self.make_user())
        self.press(event)
        self.start(quiz)
        self.assertEqual(Attempt.objects.count(), 1)
        self.assertEqual(Attendance.objects.get().source, "checkin")


# --------------------------------------------------------------------------- context


class ContextTests(GateBase):
    def setUp(self):
        super().setUp()
        self.event = self.gated()
        self.live = self.make_quiz("live", workshop=self.event)
        self.waiting = self.make_quiz(
            "upcoming", workshop=self.event, title="Later", entry_opens_at=self.now - minutes(1)
        )
        self.student = self.make_user()

    def viewers(self):
        """(label, expected locked) for each kind of visitor, logging each in."""
        yield "anonymous", True
        self.login(self.student)
        yield "not checked in", True
        self.check_in(self.student, self.event)
        yield "checked in", False
        self.client.logout()
        self.login(self.make_staff())
        yield "staff", False

    def test_programme_page(self):
        for label, expected in self.viewers():
            with self.subTest(viewer=label):
                context = self.client.get(self.page(self.event)).context
                self.assertIs(context["locked"], expected)
                self.assertIs(context["featured_locked"], expected)
                self.assertEqual(context["featured"], self.live)
                items = [item for day in context["days"] for item in day["items"]]
                self.assertEqual(len(items), 2)
                self.assertEqual([item["locked"] for item in items], [expected, expected])
                self.assertIn("state", context["checkin"])

    def test_programme_page_is_seen_by_everyone(self):
        for label, _ in self.viewers():
            with self.subTest(viewer=label):
                response = self.client.get(self.page(self.event))
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, self.live.title)
                self.assertContains(response, self.waiting.title)
                board = self.client.get(reverse("quiz_leaderboard", args=[self.live.pk]))
                self.assertEqual(board.status_code, 200)
                standings = self.client.get(
                    reverse("workshop_leaderboard", args=[self.event.slug])
                )
                self.assertEqual(standings.status_code, 200)

    def test_programme_page_setting_off(self):
        event = self.make_event(QR, slug="plain")
        self.make_quiz("live", workshop=event, title="Plain quiz")
        for label, _ in self.viewers():
            with self.subTest(viewer=label):
                context = self.client.get(self.page(event)).context
                self.assertIs(context["locked"], False)
                self.assertIs(context["featured_locked"], False)
                self.assertEqual(
                    [i["locked"] for d in context["days"] for i in d["items"]], [False]
                )

    def test_programme_page_without_quizzes(self):
        event = self.gated(slug="empty")
        context = self.client.get(self.page(event)).context
        self.assertIs(context["locked"], True)
        self.assertIs(context["featured_locked"], False)  # nothing is featured
        self.assertEqual(context["days"], [])

    def test_lock_adds_no_query_to_the_programme_page(self):
        plain = self.make_event(QR, slug="plain")
        self.make_quiz("live", workshop=plain, title="Plain quiz")
        self.make_quiz(
            "upcoming", workshop=plain, title="Plain later",
            entry_opens_at=self.now - minutes(1),
        )
        self.login(self.student)
        self.client.get(self.page(plain))  # warm the session
        with CaptureQueriesContext(connection) as off:
            self.client.get(self.page(plain))
        with CaptureQueriesContext(connection) as on:
            self.client.get(self.page(self.event))
        self.assertEqual(len(on), len(off))

    def test_quiz_detail(self):
        for label, expected in self.viewers():
            for quiz in (self.live, self.waiting):
                with self.subTest(viewer=label, quiz=quiz.title):
                    context = self.client.get(reverse("quiz_detail", args=[quiz.pk])).context
                    self.assertIs(context["locked"], expected)
                    page = self.client.get(self.page(self.event)).context
                    self.assertEqual(context["checkin"], page["checkin"])
        self.assertEqual(context["checkin"], {"state": "staff"})

    def test_quiz_detail_checkin_states(self):
        url = reverse("quiz_detail", args=[self.live.pk])
        self.assertEqual(self.client.get(url).context["checkin"], {"state": "scan"})
        self.login(self.student)
        self.assertEqual(self.client.get(url).context["checkin"], {"state": "scan"})
        self.check_in(self.student, self.event)
        self.assertEqual(self.client.get(url).context["checkin"]["state"], "done")
        plain = self.make_quiz("live", title="Plain")  # the default workshop: check-in off
        context = self.client.get(reverse("quiz_detail", args=[plain.pk])).context
        self.assertEqual(context["checkin"], {"state": "hidden"})
        self.assertIs(context["locked"], False)

    def test_hub(self):
        plain = self.make_quiz("live", title="Plain")
        for label, expected in self.viewers():
            with self.subTest(viewer=label):
                context = self.client.get(reverse("home")).context
                live = {i["quiz"].pk: i["locked"] for i in context["live_quizzes"]}
                self.assertEqual(live, {self.live.pk: expected, plain.pk: False})
                entry = {i["quiz"].pk: i["locked"] for i in context["entry_quizzes"]}
                self.assertEqual(entry, {self.waiting.pk: expected})

    def test_hub_lock_is_at_most_one_query(self):
        self.login(self.student)

        def hub_queries():
            self.client.get(reverse("home"))
            with CaptureQueriesContext(connection) as captured:
                context = self.client.get(reverse("home")).context
            return len(captured), context

        Workshop.objects.filter(pk=self.event.pk).update(activities_need_checkin=False)
        base, context = hub_queries()
        self.assertEqual([i["locked"] for i in context["live_quizzes"]], [False])

        Workshop.objects.filter(pk=self.event.pk).update(activities_need_checkin=True)
        one, context = hub_queries()
        self.assertLessEqual(one - base, 1)
        self.assertEqual([i["locked"] for i in context["live_quizzes"]], [True])

        # Many more live quizzes, in several gated programmes: the same number.
        for n in range(4):
            event = self.gated(slug=f"more-{n}", name=f"More {n}")
            for m in range(3):
                self.make_quiz("live", workshop=event, title=f"Q {n}-{m}", n_questions=0)
                self.make_quiz(
                    "upcoming", workshop=event, title=f"E {n}-{m}", n_questions=0,
                    entry_opens_at=self.now - minutes(1),
                )
        self.check_in(self.student, Workshop.objects.get(slug="more-0"))
        many, context = hub_queries()
        self.assertEqual(many, one)
        self.assertEqual(len(context["live_quizzes"]), 13)
        unlocked = {i["quiz"].workshop.slug for i in context["live_quizzes"] if not i["locked"]}
        self.assertEqual(unlocked, {"more-0"})
        unlocked = {i["quiz"].workshop.slug for i in context["entry_quizzes"] if not i["locked"]}
        self.assertEqual(unlocked, {"more-0"})

    def test_hub_asks_nothing_for_anonymous_and_staff(self):
        def hub_queries():
            self.client.get(reverse("home"))
            with CaptureQueriesContext(connection) as captured:
                self.client.get(reverse("home"))
            return len(captured)

        for user in (None, self.make_staff()):
            if user:
                self.login(user)
            Workshop.objects.filter(pk=self.event.pk).update(activities_need_checkin=False)
            base = hub_queries()
            Workshop.objects.filter(pk=self.event.pk).update(activities_need_checkin=True)
            self.assertEqual(hub_queries(), base)


class AnswerKeyTests(GateBase):
    """Fairness rule 1 is untouched: a locked student sees no key while the quiz is live."""

    def test_locked_student_sees_no_answer_key_on_a_live_quiz(self):
        event = self.gated()
        quiz = self.make_quiz("live", workshop=event)
        right = [self.right(q).text for q in quiz.questions.all()]
        self.scored(self.make_user("done@example.com", "Done"), quiz, 2, 1000)
        self.login(self.make_user())
        urls = [
            self.page(event),
            reverse("quiz_detail", args=[quiz.pk]),
            reverse("quiz_leaderboard", args=[quiz.pk]),
            reverse("workshop_leaderboard", args=[event.slug]),
            reverse("home"),
        ]
        for url in urls:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertNotContains(response, SECRET)
                for text in right:
                    self.assertNotContains(response, text)
        # No attempt: the pages that need one give nothing away either.
        take = self.client.get(reverse("quiz_take", args=[quiz.pk]))
        self.assertRedirects(take, reverse("quiz_detail", args=[quiz.pk]))
        review = self.client.get(reverse("quiz_review", args=[quiz.pk]), follow=True)
        self.assertNotContains(review, SECRET)
        question = quiz.questions.first()
        saved = self.save(quiz, question.pk, self.right(question).pk)
        self.assertEqual(saved.status_code, 409)
        self.assertNotIn(SECRET, saved.content.decode())
        self.client.post(reverse("quiz_submit", args=[quiz.pk]))
        self.assertEqual(Attempt.objects.filter(user__email="s@example.com").count(), 0)


# --------------------------------------------------------------------------- organiser


class AdminTests(GateBase):
    def setUp(self):
        super().setUp()
        self.staff = self.make_staff()
        self.login(self.staff)

    def form_data(self, event, **extra):
        return {
            "name": event.name, "slug": event.slug, "kind": event.kind,
            "starts_on": event.starts_on.isoformat(), "is_active": "on", **extra,
        }

    def form_class(self, event):
        request = self.client.get(reverse("admin:quiz_workshop_change", args=[event.pk])).wsgi_request
        request.user = self.staff
        return WorkshopAdmin(Workshop, django_admin.site).get_form(request, event)

    def test_field_is_in_the_check_in_fieldset(self):
        fields = dict(WorkshopAdmin.fieldsets)["Check-in and attendance"]["fields"]
        self.assertIn("activities_need_checkin", fields)
        event = self.make_event(QR)
        response = self.client.get(reverse("admin:quiz_workshop_change", args=[event.pk]))
        self.assertContains(response, 'name="activities_need_checkin"')
        self.assertContains(response, "Activities need check-in")

    def test_form_saves_the_setting(self):
        event = self.make_event(OFF)
        form_class = self.form_class(event)
        form = form_class(
            self.form_data(event, checkin_mode=QR, activities_need_checkin="on"), instance=event
        )
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        event.refresh_from_db()
        self.assertTrue(event.activities_need_checkin)
        form = form_class(self.form_data(event, checkin_mode=QR), instance=event)  # unticked
        self.assertTrue(form.is_valid(), form.errors)
        self.assertFalse(form.save().activities_need_checkin)

    def test_form_shows_the_validation_error(self):
        event = self.make_event(OFF)
        form = self.form_class(event)(
            self.form_data(event, checkin_mode=OFF, activities_need_checkin="on"), instance=event
        )
        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors, {"activities_need_checkin": ["Choose a check-in mode first."]}
        )

    def test_posting_the_admin_page_with_mode_off_is_a_form_error_not_a_500(self):
        event = self.make_event(OFF)
        url = reverse("admin:quiz_workshop_change", args=[event.pk])
        data = self.form_data(event, checkin_mode=OFF, activities_need_checkin="on")
        for prefix in ("partner_links", "quizzes"):
            data.update({
                f"{prefix}-TOTAL_FORMS": "0", f"{prefix}-INITIAL_FORMS": "0",
                f"{prefix}-MIN_NUM_FORMS": "0", f"{prefix}-MAX_NUM_FORMS": "1000",
            })
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Choose a check-in mode first.")
        event.refresh_from_db()
        self.assertFalse(event.activities_need_checkin)
        response = self.client.post(url, {**data, "checkin_mode": ROTATING})
        self.assertEqual(response.status_code, 302)
        event.refresh_from_db()
        self.assertEqual((event.checkin_mode, event.activities_need_checkin), (ROTATING, True))

    def test_duplicate_copies_the_setting(self):
        self.assertTrue(duplicate_workshop(self.gated(ROTATING)).activities_need_checkin)
        plain = self.make_event(QR, slug="plain")
        self.assertFalse(duplicate_workshop(plain).activities_need_checkin)

    def test_dashboard_has_the_setting_and_the_label(self):
        event = self.gated()
        plain = self.make_event(QR, slug="plain", name="Plain Day")
        rows = {w.pk: w for w in dashboard_today()["workshops"]}
        self.assertTrue(rows[event.pk].activities_need_checkin)
        self.assertFalse(rows[plain.pk].activities_need_checkin)
        response = self.client.get(reverse("admin:index"))
        self.assertContains(response, "Check-in required", count=1)
        Workshop.objects.filter(pk=event.pk).update(activities_need_checkin=False)
        self.assertNotContains(self.client.get(reverse("admin:index")), "Check-in required")


class PreflightTests(GateBase):
    LINE = "Students must check in today before they can start this quiz"

    def setUp(self):
        super().setUp()
        self.staff = self.make_staff()
        self.login(self.staff)

    def levels(self, quiz):
        return [level for level, _ in staff_views.checkin_checks(quiz)]

    def test_nothing_when_the_setting_is_off(self):
        quiz = self.make_quiz("upcoming", workshop=self.make_event(QR))
        self.assertEqual(staff_views.checkin_checks(quiz), [])
        self.assertEqual(staff_views.open_warnings(quiz), [])
        response = self.client.get(reverse("admin:quiz_quiz_change", args=[quiz.pk]))
        self.assertNotContains(response, self.LINE)

    def test_info_line_with_todays_number(self):
        event = self.gated()
        quiz = self.make_quiz("upcoming", workshop=event)
        self.assertEqual(self.levels(quiz), ["info"])
        self.assertIn(self.LINE, staff_views.checkin_checks(quiz)[0][1])
        self.assertIn("0 students have checked in today", staff_views.checkin_checks(quiz)[0][1])
        self.check_in(self.make_user(), event)
        self.check_in(self.staff, event)  # by hand: staff are not counted
        self.check_in(self.make_user("y@example.com"), event, timezone.localdate() - timedelta(days=1))
        self.assertIn("1 student has checked in today", staff_views.checkin_checks(quiz)[0][1])
        self.assertEqual(staff_views.open_warnings(quiz), [])  # nothing to confirm
        self.assertEqual(staff_views.blocking_problems(quiz), [])
        response = self.client.get(reverse("admin:quiz_quiz_change", args=[quiz.pk]))
        self.assertContains(response, self.LINE)
        self.assertContains(response, "1 student has checked in today")
        response = self.client.get(reverse("admin:quiz_quiz_open_now_detail", args=[quiz.pk]))
        self.assertContains(response, self.LINE)

    def test_warning_when_check_in_is_off(self):
        event = self.make_event(OFF)
        Workshop.objects.filter(pk=event.pk).update(activities_need_checkin=True)  # by hand
        quiz = self.make_quiz("upcoming", workshop=event)
        quiz.refresh_from_db()
        self.assertEqual(self.levels(quiz), ["info", "warning"])
        warning = staff_views.checkin_checks(quiz)[1][1]
        self.assertIn("switched off", warning)
        self.assertIn(warning, staff_views.open_warnings(quiz))
        response = self.client.get(reverse("admin:quiz_quiz_change", args=[quiz.pk]))
        self.assertContains(response, "Check-in is switched off")
        # Opening needs a second yes.
        url = reverse("admin:quiz_quiz_open_now_detail", args=[quiz.pk])
        response = self.client.post(url)
        self.assertContains(response, "Check-in is switched off")
        quiz.refresh_from_db()
        self.assertFalse(quiz.is_live)
        self.client.post(url, {"confirm": "yes"})
        quiz.refresh_from_db()
        self.assertTrue(quiz.is_live)

    def test_warning_when_check_in_is_not_open_today(self):
        for label, kw in (("before", {"days_from_now": 2}), ("after", {"days_from_now": -2})):
            with self.subTest(when=label):
                event = self.gated(slug=f"gate-{label}", **kw)
                quiz = self.make_quiz("upcoming", workshop=event, title=f"Quiz {label}")
                self.assertEqual(self.levels(quiz), ["info", "warning"])
                warning = staff_views.checkin_checks(quiz)[1][1]
                self.assertIn("Check-in is not open today", warning)
                self.assertIn(warning, staff_views.open_warnings(quiz))
                response = self.client.get(reverse("admin:quiz_quiz_change", args=[quiz.pk]))
                self.assertContains(response, "Check-in is not open today")

    def test_bulk_open_now_asks_first(self):
        event = self.gated(days_from_now=2)
        quiz = self.make_quiz("upcoming", workshop=event)
        data = {"action": "open_now", "_selected_action": [quiz.pk]}
        response = self.client.post(reverse("admin:quiz_quiz_changelist"), data)
        self.assertContains(response, "Check-in is not open today")
        quiz.refresh_from_db()
        self.assertFalse(quiz.is_live)

    def test_hidden_programme_on_its_day_does_not_warn_about_check_in(self):
        """“Open now” makes the programme visible, and then check-in works."""
        event = self.gated(is_active=False)
        quiz = self.make_quiz("upcoming", workshop=event)
        self.assertEqual(self.levels(quiz), ["info"])


class SeedTests(GateBase):
    def test_seed_event_aws_leaves_the_setting_off(self):
        from django.core.management import call_command
        from io import StringIO

        call_command("seed_event_aws", stdout=StringIO())
        self.assertFalse(
            Workshop.objects.filter(kind=Workshop.EVENT, activities_need_checkin=True).exists()
        )
        self.assertTrue(Workshop.objects.filter(kind=Workshop.EVENT).exists())

