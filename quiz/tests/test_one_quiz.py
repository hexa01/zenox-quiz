"""“One activity per student”: in a programme with the setting on, a student who has
started one quiz cannot start or enter another. Off by default, per programme.

It is an extra refusal in quiz_start and quiz_enter (after the check-in lock,
before the entry rules), never a way in. An attempt that exists is never locked
out, viewing is never locked, and staff are exempt.
"""
from django.urls import reverse
from django.utils import timezone

from .. import views
from ..admin import duplicate_workshop
from ..models import Attempt, Attendance, QuizEntry, Workshop
from .base import minutes
from .test_checkin import OFF, QR, CheckinBase


class OneQuizBase(CheckinBase):
    def setUp(self):
        super().setUp()
        self.event = self.make_event(OFF, one_activity_per_student=True)
        self.devops = self.make_quiz(workshop=self.event, title="DevOps scholarship")
        self.aiml = self.make_quiz(workshop=self.event, title="AI ML scholarship")
        self.student = self.make_user()
        self.login(self.student)

    def start(self, quiz, follow=False):
        return self.client.post(reverse("quiz_start", args=[quiz.pk]), follow=follow)

    def message(self, other):
        return views.ONE_ACTIVITY.format(title=other.title)


class SettingTests(OneQuizBase):
    def test_off_by_default(self):
        self.assertFalse(Workshop._meta.get_field("one_activity_per_student").default)
        self.assertFalse(self.workshop.one_activity_per_student)

    def test_off_means_every_quiz_can_be_played(self):
        Workshop.objects.filter(pk=self.event.pk).update(one_activity_per_student=False)
        self.start(self.devops)
        self.assertRedirects(self.start(self.aiml), reverse("quiz_take", args=[self.aiml.pk]))
        self.assertEqual(Attempt.objects.filter(user=self.student).count(), 2)

    def test_a_copy_of_the_programme_keeps_the_setting(self):
        duplicate_workshop(self.event)
        copy = Workshop.objects.exclude(pk=self.event.pk).get(name__startswith=self.event.name)
        self.assertTrue(copy.one_activity_per_student)


class StartTests(OneQuizBase):
    def test_first_quiz_starts_and_the_second_is_refused(self):
        self.assertRedirects(self.start(self.devops), reverse("quiz_take", args=[self.devops.pk]))
        response = self.start(self.aiml, follow=True)
        self.assertRedirects(response, reverse("quiz_detail", args=[self.aiml.pk]))
        self.assertEqual(self.said(response), [self.message(self.devops)])
        self.assertFalse(Attempt.objects.filter(quiz=self.aiml).exists())

    def test_either_quiz_can_be_the_one(self):
        self.start(self.aiml)
        self.start(self.devops)
        self.assertEqual(
            list(Attempt.objects.filter(user=self.student).values_list("quiz_id", flat=True)),
            [self.aiml.pk],
        )

    def test_still_refused_after_submitting_the_first(self):
        self.start(self.devops)
        Attempt.objects.get(quiz=self.devops).finalize()
        self.start(self.aiml)
        self.assertFalse(Attempt.objects.filter(quiz=self.aiml).exists())

    def test_still_refused_after_the_first_quiz_closed(self):
        self.start(self.devops)
        type(self.devops).objects.filter(pk=self.devops.pk).update(
            opens_at=timezone.now() - minutes(600)
        )
        self.start(self.aiml)
        self.assertFalse(Attempt.objects.filter(quiz=self.aiml).exists())

    def test_the_chosen_quiz_can_be_continued_and_submitted(self):
        self.start(self.devops)
        self.assertRedirects(self.start(self.devops), reverse("quiz_take", args=[self.devops.pk]))
        self.assertEqual(self.client.get(reverse("quiz_take", args=[self.devops.pk])).status_code, 200)
        self.client.post(reverse("quiz_submit", args=[self.devops.pk]))
        self.assertTrue(Attempt.objects.get(quiz=self.devops).is_submitted)

    def test_an_attempt_that_already_exists_is_never_locked_out(self):
        # both started before the setting was switched on
        Attempt.objects.create(user=self.student, quiz=self.devops)
        Attempt.objects.create(user=self.student, quiz=self.aiml)
        for quiz in (self.devops, self.aiml):
            self.assertRedirects(self.start(quiz), reverse("quiz_take", args=[quiz.pk]))
            self.assertEqual(self.client.get(reverse("quiz_take", args=[quiz.pk])).status_code, 200)

    def test_another_student_is_not_affected(self):
        self.start(self.devops)
        self.login(self.make_user("b@example.com"))
        self.assertRedirects(self.start(self.aiml), reverse("quiz_take", args=[self.aiml.pk]))

    def test_a_quiz_in_another_programme_does_not_count(self):
        elsewhere = self.make_quiz(title="Workshop quiz")  # the default workshop
        self.start(elsewhere)
        self.assertRedirects(self.start(self.devops), reverse("quiz_take", args=[self.devops.pk]))
        other_event = self.make_event(OFF, slug="other", name="Other", one_activity_per_student=True)
        there = self.make_quiz(workshop=other_event, title="There")
        self.assertRedirects(self.start(there), reverse("quiz_take", args=[there.pk]))

    def test_staff_are_exempt(self):
        self.login(self.make_staff())
        self.start(self.devops)
        self.assertRedirects(self.start(self.aiml), reverse("quiz_take", args=[self.aiml.pk]))

    def test_the_refusal_does_not_record_attendance_or_entry(self):
        self.start(self.devops)
        before = Attendance.objects.count()
        gated = self.make_quiz(
            workshop=self.event, title="Entry quiz",
            entry_opens_at=timezone.now() - minutes(1), entry_minutes=30,
        )
        self.start(gated, follow=True)  # follow: the page shows (and clears) the message
        response = self.client.post(reverse("quiz_enter", args=[gated.pk]), follow=True)
        self.assertEqual(self.said(response), [self.message(self.devops)])
        self.assertFalse(QuizEntry.objects.filter(quiz=gated).exists())
        self.assertFalse(Attempt.objects.filter(quiz=gated).exists())
        self.assertEqual(Attendance.objects.count(), before)

    def test_it_is_not_a_way_past_the_check_in_lock(self):
        Workshop.objects.filter(pk=self.event.pk).update(
            checkin_mode=QR, activities_need_checkin=True
        )
        response = self.start(self.devops, follow=True)
        self.assertEqual(self.said(response), [views.CHECKIN_REQUIRED])
        self.assertFalse(Attempt.objects.exists())

    def test_it_is_not_a_way_past_entry_rules(self):
        late = self.make_quiz(
            workshop=self.event, title="Missed",
            entry_opens_at=timezone.now() - minutes(90), entry_minutes=10,
        )
        self.start(late)
        self.assertFalse(Attempt.objects.exists())
        # and being refused there has not used up the student's one quiz
        self.assertRedirects(self.start(self.devops), reverse("quiz_take", args=[self.devops.pk]))


class PageTests(OneQuizBase):
    def items(self):
        response = self.client.get(self.event.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        return response, {
            item["quiz"].pk: item for day in response.context["days"] for item in day["items"]
        }

    def test_nothing_is_marked_before_a_choice(self):
        response, items = self.items()
        self.assertIsNone(items[self.devops.pk]["played_other"])
        self.assertIsNone(items[self.aiml.pk]["played_other"])
        self.assertIsNone(response.context["featured_played_other"])

    def test_the_other_quiz_is_marked_and_theirs_is_featured(self):
        self.start(self.aiml)
        response, items = self.items()
        self.assertIsNone(items[self.aiml.pk]["played_other"])
        self.assertEqual(items[self.devops.pk]["played_other"], self.aiml)
        self.assertEqual(response.context["featured"], self.aiml)
        self.assertContains(response, "Each student can play one activity here.")

    def test_quiz_page_says_which_quiz_they_played_and_has_no_start_button(self):
        self.start(self.aiml)
        response = self.client.get(reverse("quiz_detail", args=[self.devops.pk]))
        self.assertEqual(response.context["played_other"], self.aiml)
        self.assertNotContains(response, reverse("quiz_start", args=[self.devops.pk]))
        mine = self.client.get(reverse("quiz_detail", args=[self.aiml.pk]))
        self.assertIsNone(mine.context["played_other"])

    def test_viewing_is_never_locked(self):
        self.start(self.aiml)
        for name in ("quiz_detail", "quiz_leaderboard"):
            self.assertEqual(self.client.get(reverse(name, args=[self.devops.pk])).status_code, 200)

    def test_logged_out_and_staff_see_nothing_marked(self):
        self.start(self.aiml)
        self.client.logout()
        _, items = self.items()
        self.assertIsNone(items[self.devops.pk]["played_other"])
        staff = self.make_staff()
        Attempt.objects.create(user=staff, quiz=self.aiml)
        self.login(staff)
        _, items = self.items()
        self.assertIsNone(items[self.devops.pk]["played_other"])


class ChoosePanelTests(OneQuizBase):
    """Before a student has chosen, every quiz that is equally next gets a panel."""

    def panels(self):
        response = self.client.get(self.event.get_absolute_url())
        return response, [f["quiz"] for f in response.context["featured_items"]]

    def test_both_live_quizzes_have_a_panel_before_the_choice(self):
        response, quizzes = self.panels()
        self.assertEqual(quizzes, [self.devops, self.aiml])
        self.assertContains(response, "Choose one. You can play only one of these.")
        self.assertContains(response, 'class="feature"', count=2)

    def test_only_the_chosen_quiz_has_a_panel_after_the_choice(self):
        self.start(self.aiml)
        response, quizzes = self.panels()
        self.assertEqual(quizzes, [self.aiml])
        self.assertNotContains(response, "Choose one.")

    def test_one_panel_when_the_setting_is_off(self):
        Workshop.objects.filter(pk=self.event.pk).update(one_activity_per_student=False)
        response, quizzes = self.panels()
        self.assertEqual(quizzes, [self.devops])
        self.assertNotContains(response, "Choose one.")

    def test_logged_out_visitor_sees_both(self):
        self.client.logout()
        _, quizzes = self.panels()
        self.assertEqual(quizzes, [self.devops, self.aiml])
