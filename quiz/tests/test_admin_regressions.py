"""Regression tests for bugs found on the organiser side (admin, seeds, exports)."""

from io import StringIO

from django.contrib.auth.models import Permission
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from ..admin_site import today
from ..management.commands.seed_demo import LOGIN_EMAIL, LOGIN_PASSWORD
from ..models import Answer, Attempt, Choice, Quiz, QuizEntry, Workshop
from .test_admin import GOOD, StaffBase
from .base import Base, User, minutes


class ViewOnlyStaffTests(Base):
    """A staff account that may only look at quizzes must not be able to change them."""

    def setUp(self):
        super().setUp()
        self.viewer = self.make_user("viewer@example.com", "Viewer", is_staff=True)
        self.viewer.user_permissions.set(
            Permission.objects.filter(codename__in=["view_quiz", "view_workshop"])
        )
        self.quiz = self.make_quiz("closed")
        self.student = self.make_user()
        self.attempt(self.student, self.quiz, submit_at=self.now - minutes(100))
        QuizEntry.objects.create(user=self.student, quiz=self.quiz)
        self.login(self.viewer)

    def act(self, action, model="quiz", pk=None):
        return self.client.post(
            reverse(f"admin:quiz_{model}_changelist"),
            {"action": action, "_selected_action": [pk or self.quiz.pk], "confirm": "yes"},
        )

    def test_list_actions_that_change_things_are_not_available(self):
        self.assertEqual(self.client.get(reverse("admin:quiz_quiz_changelist")).status_code, 200)
        self.act("reset_attempts")
        self.assertEqual(Attempt.objects.count(), 1)
        self.act("clear_entries")
        self.assertEqual(QuizEntry.objects.count(), 1)
        before = Quiz.objects.get(pk=self.quiz.pk).opens_at
        self.act("open_now")
        self.assertEqual(Quiz.objects.get(pk=self.quiz.pk).opens_at, before)
        self.act("duplicate", "workshop", self.workshop.pk)
        self.assertEqual(Workshop.objects.count(), 1)

    def test_regrade_list_action_is_not_available(self):
        question = self.quiz.questions.first()
        Answer.objects.create(
            attempt=Attempt.objects.get(user=self.student), question=question,
            choice=self.wrong(question),
        )
        Choice.objects.filter(question=question).update(is_correct=True)  # no signal: no regrade
        self.act("regrade")
        self.assertEqual(Attempt.objects.get(user=self.student).score, 0)

    def test_buttons_that_change_things_are_refused(self):
        for name in ["open_now_detail", "close_now_detail", "open_entry_detail",
                     "close_entry_detail", "import_detail", "regrade_detail", "reset_detail",
                     "clear_entries_detail"]:
            url = reverse(f"admin:quiz_quiz_{name}", args=[self.quiz.pk])
            with self.subTest(name=name):
                self.assertEqual(self.client.post(url, {"confirm": "yes"}).status_code, 403)
        self.assertEqual(Attempt.objects.count(), 1)
        self.assertEqual(QuizEntry.objects.count(), 1)

    def test_export_is_still_allowed(self):
        response = self.act("export_results")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/csv; charset=utf-8")


class GetNeverChangesTests(StaffBase):
    def test_recalculate_scores_needs_a_post(self):
        quiz = self.make_quiz("closed")
        student = self.make_user()
        question = quiz.questions.first()
        self.attempt(student, quiz, answers=[self.wrong(question)], submit_at=self.now - minutes(100))
        # Change the key behind the signals' back, so nothing has regraded yet.
        Choice.objects.filter(pk=self.wrong(question).pk).update(is_correct=True)
        url = self.quiz_url("regrade_detail", quiz)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Attempt.objects.get(user=student).score, 0)
        response = self.client.post(url, {"confirm": "yes"}, follow=True)
        self.assertEqual(Attempt.objects.get(user=student).score, 1)
        self.assertIn("Scores recalculated", " ".join(self.messages(response)))


class BadAddressTests(StaffBase):
    def test_an_id_that_is_not_a_number_is_a_404_not_a_crash(self):
        self.client.raise_request_exception = False
        quiz = self.make_quiz("live")
        urls = [
            reverse(f"admin:quiz_quiz_{name}", args=[quiz.pk]).replace(f"/{quiz.pk}/", "/abc/")
            for name in ["open_now_detail", "close_now_detail", "entries_detail", "export_detail",
                         "import_detail", "reset_detail", "leaderboard_detail"]
        ] + [
            reverse(f"admin:quiz_workshop_{name}", args=[self.workshop.pk]).replace(
                f"/{self.workshop.pk}/", "/abc/"
            )
            for name in ["export_detail", "shift_dates_detail", "duplicate_detail"]
        ]
        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 404)
        # Django's own change page must keep answering too (it redirects with a message).
        self.assertEqual(self.client.get("/admin/quiz/quiz/abc/change/").status_code, 302)

    def test_an_id_that_does_not_exist_is_a_404(self):
        for name in ["open_now_detail", "entries_detail", "export_detail"]:
            url = reverse(f"admin:quiz_quiz_{name}", args=[999999])
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 404)


class OpenEntryOnAPassedDraftTests(StaffBase):
    def test_confirmation_says_the_questions_open_at_once(self):
        # Unpublished, and its opening time passed five minutes ago: publishing makes it live.
        quiz = self.make_quiz("draft")
        url = self.quiz_url("open_entry_detail", quiz)
        response = self.client.post(url)
        self.assertEqual(response.status_code, 200)  # asks first
        self.assertFalse(Quiz.objects.get(pk=quiz.pk).is_published)
        self.assertNotContains(response, "The questions stay hidden")
        self.assertContains(response, "opens the questions to students straight away")
        self.client.post(url, {"confirm": "yes"})
        self.assertEqual(Quiz.objects.get(pk=quiz.pk).status, "live")

    def test_a_future_draft_still_keeps_its_questions_hidden(self):
        quiz = self.make_quiz("draft", opens_at=self.now + minutes(50))
        response = self.client.post(self.quiz_url("open_entry_detail", quiz))
        self.assertContains(response, "The questions stay hidden")


class DraftEntryOnTheDashboardTests(StaffBase):
    def test_a_draft_quiz_is_not_announced_as_entry_open(self):
        # Students cannot see an unpublished quiz, so they cannot enter it either.
        quiz = self.make_quiz(
            "draft", opens_at=self.now + minutes(50), entry_opens_at=self.now - minutes(2),
            entry_minutes=15,
        )
        student = self.make_user()
        self.login(student)
        self.assertEqual(self.client.post(reverse("quiz_enter", args=[quiz.pk])).status_code, 404)
        self.login(self.staff)
        self.assertEqual(today()["entering"], [])
        response = self.client.get(reverse("admin:index"))
        self.assertNotContains(response, "Entry open")
        self.assertContains(response, "Open entry now")
        # The quiz page offers "Open entry now" (which publishes), not "Close entry now".
        page = self.client.get(reverse("admin:quiz_quiz_change", args=[quiz.pk]))
        self.assertContains(page, self.quiz_url("open_entry_detail", quiz))
        self.assertNotContains(page, self.quiz_url("close_entry_detail", quiz))


class ImportOrderTests(StaffBase):
    def test_imported_questions_come_after_the_existing_ones(self):
        quiz = self.make_quiz("draft", n_questions=3)
        first, second, last = quiz.questions.all()
        first.delete()
        second.delete()  # the one left has order 3
        self.client.post(self.quiz_url("import_detail", quiz), {"text": GOOD, "_import": "1"})
        self.assertEqual(
            list(quiz.questions.values_list("text", flat=True)),
            [last.text, "Capital of Nepal?", "2 + 2?"],
        )


def seed_final(**kw):
    out = StringIO()
    call_command("seed_final", stdout=out, **kw)
    return out.getvalue()


class SeedOnRestartTests(TestCase):
    """What docker/entrypoint.sh runs on every start: seed_final --if-empty --only [--demo]."""

    def test_restart_after_the_organiser_renamed_the_workshop_address(self):
        seed_final(if_empty=True, only=True, date="2026-12-18")
        workshop = Workshop.objects.get(slug="genai-workshop")
        workshop.slug = "genai-december"  # "Web address name" on the workshop page
        workshop.save()
        out = seed_final(if_empty=True, only=True)
        workshop.refresh_from_db()
        self.assertTrue(workshop.is_active)
        self.assertEqual(Workshop.objects.count(), 1)
        self.assertEqual(Quiz.objects.count(), 3)
        self.assertIn("left unchanged", out)

    def test_restart_does_not_hide_a_workshop_the_organiser_made(self):
        seed_final(if_empty=True, only=True, date="2026-12-18")
        Workshop.objects.get(slug="genai-workshop").delete()
        own = Workshop.objects.create(name="January batch", slug="january", is_active=True)
        Quiz.objects.create(workshop=own, title="Day one", opens_at="2027-01-05T14:00:00Z")
        seed_final(if_empty=True, only=True)
        own.refresh_from_db()
        self.assertTrue(own.is_active)
        self.assertEqual(Workshop.objects.count(), 1)

    def test_demo_data_alone_still_counts_as_empty(self):
        call_command("seed_demo", stdout=StringIO())
        seed_final(if_empty=True, only=True)
        self.assertEqual(Quiz.objects.filter(workshop__slug="genai-workshop").count(), 3)


class DemoLoginTests(TestCase):
    def test_no_demo_account_can_log_in_by_default(self):
        out = StringIO()
        call_command("seed_demo", stdout=out)
        self.assertFalse(User.objects.get(username=LOGIN_EMAIL).has_usable_password())
        self.assertFalse(self.client.login(username=LOGIN_EMAIL, password=LOGIN_PASSWORD))
        self.assertNotIn(LOGIN_PASSWORD, out.getvalue())
        self.assertFalse(
            [u.username for u in User.objects.filter(is_staff=False) if u.has_usable_password()]
        )

    def test_server_start_up_never_creates_a_known_password(self):
        seed_final(if_empty=True, only=True, demo=True)
        self.assertFalse(self.client.login(username=LOGIN_EMAIL, password=LOGIN_PASSWORD))

    def test_with_login_gives_the_demo_student_the_password(self):
        out = StringIO()
        call_command("seed_demo", with_login=True, stdout=out)
        self.assertTrue(self.client.login(username=LOGIN_EMAIL, password=LOGIN_PASSWORD))
        self.assertIn(f"{LOGIN_EMAIL} / {LOGIN_PASSWORD}", out.getvalue())


class StaleAdminPageTests(StaffBase):
    """An admin page opened before a log-in in another tab has an out-of-date token."""

    def test_logging_out_from_a_stale_admin_page_reloads_it_instead_of_a_403(self):
        strict = self.client_class(enforce_csrf_checks=True)
        strict.force_login(self.staff)
        page = reverse("admin:quiz_quiz_changelist")
        resp = strict.post(
            reverse("admin:logout"), {"csrfmiddlewaretoken": "x" * 64}, HTTP_REFERER=page
        )
        self.assertRedirects(resp, page, fetch_redirect_response=False)
        html = strict.get(page).content.decode()
        self.assertIn("This page was out of date", html)
        self.assertIn("_auth_user_id", strict.session)  # still logged in: nothing was done

    def test_a_stale_admin_form_never_redirects_off_the_admin(self):
        strict = self.client_class(enforce_csrf_checks=True)
        strict.force_login(self.staff)
        for referer in ("https://evil.example/admin/", "/quiz/1/", ""):
            resp = strict.post(reverse("admin:logout"), {}, HTTP_REFERER=referer)
            self.assertRedirects(resp, reverse("admin:index"), fetch_redirect_response=False)


class PhoneInExportsTests(StaffBase):
    """The organiser's CSV files carry the phone a student gave; public pages never do."""

    def test_phone_is_in_the_results_csv_and_never_on_public_pages(self):
        from ..exports import quiz_results_rows, workshop_results_rows
        from ..models import StudentProfile

        quiz = self.make_quiz("closed")
        winner = self.make_user("winner@example.com", "Winner")
        StudentProfile.objects.create(user=winner, phone="9812345678")
        self.attempt(winner, quiz, answers=[self.right(q) for q in quiz.questions.all()])
        self.assertEqual(quiz_results_rows(quiz)[1][3], "9812345678")
        self.assertEqual(workshop_results_rows(quiz.workshop)[1][3], "9812345678")
        self.client.logout()
        for url in (
            reverse("quiz_leaderboard", args=[quiz.pk]),
            reverse("quiz_review", args=[quiz.pk]),
            reverse("workshop_leaderboard", args=[quiz.workshop.slug]),
            reverse("overall_leaderboard"),
            reverse("home"),
        ):
            self.assertNotContains(self.client.get(url), "9812345678")
