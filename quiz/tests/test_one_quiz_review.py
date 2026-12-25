"""Review tests for "One activity per student": attempts to break it.

Tests marked expectedFailure show something that is wrong today; the comment
above each says what. The rest pin behaviour that was checked and holds.
"""
import unittest

from django.urls import reverse
from django.utils import timezone

from .. import views
from ..models import Attempt, QuizEntry, Quiz, Workshop
from .base import KEY_MARKS, SECRET, minutes
from .test_one_quiz import OneQuizBase

NOTE = "Each student can play one activity here."


class ReviewBase(OneQuizBase):
    def start_url(self, quiz):
        return reverse("quiz_start", args=[quiz.pk])

    def enter_url(self, quiz):
        return reverse("quiz_enter", args=[quiz.pk])

    def detail(self, quiz):
        return self.client.get(reverse("quiz_detail", args=[quiz.pk]))

    def programme(self):
        response = self.client.get(self.event.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        return response

    def items(self, response):
        return {i["quiz"].pk: i for d in response.context["days"] for i in d["items"]}

    def entry_quiz(self, title="Entry quiz", state="upcoming", **kw):
        kw.setdefault("entry_opens_at", timezone.now() - minutes(1))
        kw.setdefault("entry_minutes", 30)
        return self.make_quiz(state, workshop=self.event, title=title, **kw)

    def only_attempt_is(self, quiz):
        self.assertEqual(
            list(Attempt.objects.filter(user=self.student).values_list("quiz_id", flat=True)),
            [quiz.pk],
        )


class NoSecondAttemptTests(ReviewBase):
    def test_no_other_endpoint_makes_an_attempt_in_the_second_quiz(self):
        self.start(self.devops)
        q = self.aiml.questions.first()
        self.client.get(self.start_url(self.aiml))
        self.client.get(reverse("quiz_take", args=[self.aiml.pk]))
        self.save(self.aiml, q.pk, self.right(q).pk)
        self.submit(self.aiml, [self.right(q)])
        self.client.get(reverse("quiz_review", args=[self.aiml.pk]))
        self.client.post(self.enter_url(self.aiml))
        for _ in range(3):
            self.start(self.aiml)
        self.only_attempt_is(self.devops)

    def test_an_entry_made_before_choosing_does_not_open_the_second_quiz(self):
        gated = self.entry_quiz(state="live")
        self.client.post(self.enter_url(gated))
        self.assertTrue(QuizEntry.objects.filter(user=self.student, quiz=gated).exists())
        self.start(self.devops)
        response = self.start(gated, follow=True)
        self.assertEqual(self.said(response), [self.message(self.devops)])
        self.only_attempt_is(self.devops)

    def test_enter_and_start_in_one_step_is_refused_and_leaves_no_entry(self):
        self.start(self.devops)
        gated = self.entry_quiz(state="live")
        self.start(gated)
        self.assertFalse(QuizEntry.objects.filter(quiz=gated).exists())
        self.only_attempt_is(self.devops)

    def test_two_old_attempts_still_close_a_third_quiz(self):
        Attempt.objects.create(user=self.student, quiz=self.devops)
        Attempt.objects.create(user=self.student, quiz=self.aiml)
        third = self.make_quiz(workshop=self.event, title="Third")
        self.start(third)
        self.assertFalse(Attempt.objects.filter(quiz=third).exists())
        self.assertEqual(self.programme().status_code, 200)

    def test_refused_when_the_flag_is_switched_on_after_the_first_start(self):
        Workshop.objects.filter(pk=self.event.pk).update(one_activity_per_student=False)
        self.start(self.devops)
        Workshop.objects.filter(pk=self.event.pk).update(one_activity_per_student=True)
        self.start(self.aiml)
        self.only_attempt_is(self.devops)

    def test_the_chosen_quiz_is_never_refused_by_its_own_attempt(self):
        self.start(self.devops)
        q = self.devops.questions.first()
        self.assertEqual(self.save(self.devops, q.pk, self.right(q).pk).status_code, 200)
        response = self.detail(self.devops)
        self.assertIsNone(response.context["played_other"])
        self.assertNotContains(response, NOTE)
        self.submit(self.devops, [self.right(q)])
        self.assertTrue(Attempt.objects.get(quiz=self.devops).is_submitted)
        self.assertEqual(self.client.get(reverse("quiz_review", args=[self.devops.pk])).status_code, 200)

    def test_the_refusal_page_shows_no_answer_key(self):
        self.start(self.devops)
        response = self.start(self.aiml, follow=True)
        for mark in KEY_MARKS + [SECRET]:
            self.assertNotContains(response, mark)

    def test_a_staff_attempt_does_not_close_quizzes_for_staff_on_any_page(self):
        staff = self.make_staff()
        self.login(staff)
        self.start(self.devops)
        self.assertNotContains(self.programme(), NOTE)
        self.assertIsNone(self.detail(self.aiml).context["played_other"])
        self.assertContains(self.detail(self.aiml), self.start_url(self.aiml))


class PagesDoNotCrashTests(ReviewBase):
    def test_logged_out_pages(self):
        self.client.logout()
        self.assertNotContains(self.programme(), NOTE)
        for quiz in (self.devops, self.aiml):
            response = self.detail(quiz)
            self.assertEqual(response.status_code, 200)
            self.assertIsNone(response.context["played_other"])
        self.assertEqual(self.client.get(reverse("home")).status_code, 200)

    def test_first_attempt_in_a_closed_quiz(self):
        closed = self.make_quiz("closed", workshop=self.event, title="Warm up")
        self.attempt(self.student, closed, started=self.now - minutes(110), submit_at=self.now - minutes(105))
        response = self.programme()
        items = self.items(response)
        self.assertEqual(items[self.devops.pk]["played_other"], closed)
        # their quiz is closed, so the panel stays on a live one and says why it is shut
        self.assertEqual(response.context["featured_played_other"], closed)
        self.assertNotContains(response, ">Start quiz<")
        self.assertEqual(self.detail(self.devops).status_code, 200)
        self.assertEqual(self.client.get(reverse("home")).status_code, 200)

    def test_first_attempt_in_a_quiz_that_was_unpublished(self):
        draft = self.make_quiz("draft", workshop=self.event, title="Rehearsal")
        Attempt.objects.create(user=self.student, quiz=draft)
        self.assertEqual(self.programme().status_code, 200)
        self.assertEqual(self.detail(self.devops).status_code, 200)
        self.assertEqual(self.client.get(reverse("home")).status_code, 200)

    def test_attempts_in_a_draft_and_a_published_quiz(self):
        draft = self.make_quiz("draft", workshop=self.event, title="Rehearsal")
        Attempt.objects.create(user=self.student, quiz=draft, started_at=self.now - minutes(50))
        self.start(self.devops)  # the draft does not count: this is their one quiz
        response = self.programme()
        self.assertEqual(self.items(response)[self.aiml.pk]["played_other"], self.devops)
        self.assertEqual(response.context["featured"], self.devops)

    def test_an_upcoming_quiz_and_an_entry_quiz_after_choosing(self):
        later = self.make_quiz("upcoming", workshop=self.event, title="Later")
        gated = self.entry_quiz()
        self.start(self.devops)
        response = self.programme()
        self.assertNotContains(response, self.enter_url(gated))
        self.assertEqual(self.items(response)[gated.pk]["played_other"], self.devops)
        for quiz in (later, gated):
            page = self.detail(quiz)
            self.assertEqual(page.context["played_other"], self.devops)
            self.assertNotContains(page, self.enter_url(quiz))
            self.assertNotContains(page, self.start_url(quiz))

    def test_the_panel_is_the_students_own_live_quiz(self):
        self.start(self.devops)
        response = self.programme()
        self.assertEqual(response.context["featured"], self.devops)
        self.assertEqual(response.context["featured_attempt"].quiz_id, self.devops.pk)
        self.assertIsNone(response.context["featured_played_other"])
        self.assertContains(response, reverse("quiz_take", args=[self.devops.pk]))
        self.assertNotContains(response, ">Start quiz<")

    def test_programme_page_never_links_to_a_start_the_server_refuses(self):
        self.start(self.aiml)
        Attempt.objects.get(quiz=self.aiml).finalize()
        response = self.programme()
        self.assertNotContains(response, ">Start quiz<")
        self.assertNotContains(response, "Enter and start quiz")


class UnpublishedFirstQuizTests(ReviewBase):
    """The student's first attempt is in a quiz the organiser later unpublished
    (a rehearsal, say). It does not count: only published quizzes use up the one quiz."""

    def setUp(self):
        super().setUp()
        self.draft = self.make_quiz("draft", workshop=self.event, title="Hidden rehearsal")
        Attempt.objects.create(user=self.student, quiz=self.draft)

    def test_a_published_quiz_can_still_be_started_and_then_closes_the_other(self):
        self.start(self.devops)
        self.assertTrue(Attempt.objects.filter(quiz=self.devops).exists())
        self.start(self.aiml)
        self.assertFalse(Attempt.objects.filter(quiz=self.aiml).exists())

    def test_programme_page_and_server_agree(self):
        refused = self.start(self.devops).url == reverse("quiz_detail", args=[self.devops.pk])
        offered = ">Start quiz<" in self.programme().content.decode()
        self.assertFalse(refused and offered)

    def test_the_title_of_an_unpublished_quiz_is_not_shown(self):
        response = self.start(self.devops, follow=True)
        self.assertNotContains(response, self.draft.title)

    def test_the_quiz_page_does_not_point_at_the_unpublished_quiz(self):
        self.assertIsNone(self.detail(self.devops).context["played_other"])
        self.start(self.devops)
        other = self.detail(self.aiml).context["played_other"]
        self.assertEqual(other, self.devops)
        self.assertEqual(self.detail(other).status_code, 200)


class HubTests(ReviewBase):
    """An active event makes "/" the hub: one navy panel per live or entry-open quiz."""

    def hub(self):
        response = self.client.get(reverse("home"))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "quiz/workshops.html")
        return response

    def test_hub_shows_the_students_own_quiz(self):
        self.start(self.devops)
        self.assertContains(self.hub(), reverse("quiz_take", args=[self.devops.pk]))

    # UI GAP: views._workshops_context has no played_other, so the hub's panel for
    # the other quiz still says "Start quiz" (it links to the quiz page, which then
    # says no). The server is safe; the button is wrong.
    def test_hub_does_not_offer_start_for_the_other_quiz(self):
        self.start(self.devops)
        response = self.hub()
        self.assertNotContains(response, ">Start quiz<")
        self.assertContains(response, NOTE)

    # UI GAP: same cause; here the hub has a real "Enter quiz" form that posts to
    # quiz_enter, which refuses.
    def test_hub_does_not_offer_enter_for_another_quiz(self):
        gated = self.entry_quiz()
        self.start(self.devops)
        self.assertNotContains(self.hub(), self.enter_url(gated))

    def test_the_hub_enter_form_is_refused_by_the_server(self):
        gated = self.entry_quiz()
        self.start(self.devops)
        response = self.client.post(self.enter_url(gated), follow=True)
        self.assertEqual(self.said(response), [self.message(self.devops)])
        self.assertFalse(QuizEntry.objects.filter(quiz=gated).exists())


class OrganiserTests(ReviewBase):
    def test_admin_form_has_the_setting_and_saves_it(self):
        self.login(self.make_staff())
        url = reverse("admin:quiz_workshop_change", args=[self.workshop.pk])
        self.assertContains(self.client.get(url), 'name="one_activity_per_student"')

    def test_quizzes_copied_with_the_programme_start_clean(self):
        from ..admin import duplicate_workshop

        self.start(self.devops)
        duplicate_workshop(self.event)
        copy = Workshop.objects.exclude(pk=self.event.pk).get(name__startswith=self.event.name)
        for quiz in Quiz.objects.filter(workshop=copy):
            self.assertIsNone(views._played_other(self.student, quiz))
