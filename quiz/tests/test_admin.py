"""Organiser side: dashboard, one-click actions, pre-flight, import, exports, entries."""

import csv
import io
from datetime import timedelta

from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from .. import staff_views
from ..admin import duplicate_workshop
from ..admin_site import live_badge, today
from ..exports import BOM, quiz_results_rows, workshop_results_rows
from ..models import (
    Attempt, Choice, Question, Quiz, QuizEntry, Workshop, leaderboard_cache_key,
    standings_cache_key,
)
from .base import Base, User, minutes

GOOD = "Q: Capital of Nepal?\n* Kathmandu\n- Pokhara\nE: It is.\n\nQ: 2 + 2?\n- 3\n* 4\n"


def parse_csv(response):
    text = response.content.decode("utf-8")
    assert text.startswith(BOM)
    return list(csv.reader(io.StringIO(text[len(BOM):])))


class StaffBase(Base):
    def setUp(self):
        super().setUp()
        self.staff = self.make_staff()
        self.login(self.staff)

    def quiz_url(self, name, quiz):
        return reverse(f"admin:quiz_quiz_{name}", args=[quiz.pk])

    def workshop_url(self, name, workshop=None):
        return reverse(f"admin:quiz_workshop_{name}", args=[(workshop or self.workshop).pk])

    def messages(self, response):
        return [str(m) for m in response.context["messages"]]


# --------------------------------------------------------------------------- permissions


class PermissionTests(Base):
    QUIZ_VIEWS = [
        "open_now_detail", "close_now_detail", "open_entry_detail", "close_entry_detail",
        "import_detail", "export_detail", "leaderboard_detail", "answers_detail",
        "student_page_detail", "regrade_detail", "reset_detail", "entries_detail",
        "clear_entries_detail",
    ]
    WORKSHOP_VIEWS = [
        "standings_detail", "student_page_detail", "export_detail", "shift_dates_detail",
        "duplicate_detail",
    ]

    def urls(self, quiz):
        return (
            [reverse(f"admin:quiz_quiz_{n}", args=[quiz.pk]) for n in self.QUIZ_VIEWS]
            + [reverse(f"admin:quiz_workshop_{n}", args=[self.workshop.pk]) for n in self.WORKSHOP_VIEWS]
            + [reverse("admin:index"), reverse("admin:quiz_quizentry_changelist")]
        )

    def test_students_and_anonymous_are_sent_to_the_admin_login(self):
        quiz = self.make_quiz("draft", opens_at=self.now + minutes(600))
        student = self.make_user()
        self.attempt(student, quiz, submit_at=self.now)
        QuizEntry.objects.create(user=student, quiz=quiz)
        before = Quiz.objects.values_list("opens_at", "is_published", "entry_opens_at").get(pk=quiz.pk)
        for user in [None, student]:
            if user:
                self.login(user)
            for url in self.urls(quiz):
                for method in ("get", "post"):
                    with self.subTest(user=user, url=url, method=method):
                        resp = getattr(self.client, method)(url, {"confirm": "yes", "text": GOOD})
                        self.assertEqual(resp.status_code, 302)
                        self.assertIn("/admin/login/", resp["Location"])
        after = Quiz.objects.values_list("opens_at", "is_published", "entry_opens_at").get(pk=quiz.pk)
        self.assertEqual(before, after)
        self.assertEqual(Workshop.objects.count(), 1)
        self.assertEqual(Attempt.objects.count(), 1)
        self.assertEqual(QuizEntry.objects.count(), 1)
        self.assertEqual(quiz.questions.count(), 2)

    def test_every_view_answers_for_staff(self):
        self.login(self.make_staff())
        quiz = self.make_quiz("live")
        for url in self.urls(quiz):
            with self.subTest(url=url):
                self.assertIn(self.client.get(url).status_code, (200, 302))


# --------------------------------------------------------------------------- open / close


class OpenNowTests(StaffBase):
    def draft(self, **kw):
        return self.make_quiz("draft", opens_at=self.now + minutes(600), **kw)

    def open(self, quiz, **data):
        return self.client.post(self.quiz_url("open_now_detail", quiz), data)

    def test_one_click_opens_a_clean_quiz(self):
        quiz = self.draft()
        resp = self.open(quiz, next=reverse("admin:index"))
        self.assertRedirects(resp, reverse("admin:index"), fetch_redirect_response=False)
        quiz.refresh_from_db()
        self.assertEqual(quiz.status, "live")
        self.assertTrue(quiz.is_published)

    def test_get_never_opens(self):
        quiz = self.draft()
        resp = self.client.get(self.quiz_url("open_now_detail", quiz))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Open now")
        quiz.refresh_from_db()
        self.assertEqual(quiz.status, "draft")

    def test_refused_without_questions(self):
        quiz = self.draft(n_questions=0)
        resp = self.open(quiz, confirm="yes")
        self.assertEqual(resp.status_code, 302)
        quiz.refresh_from_db()
        self.assertEqual(quiz.status, "draft")
        page = self.client.get(resp["Location"])
        self.assertTrue(any("no questions" in m for m in self.messages(page)))

    def test_refused_when_a_question_has_no_or_two_correct_choices(self):
        for n_correct in (0, 2):
            with self.subTest(n_correct=n_correct):
                quiz = self.draft(title=f"Bad {n_correct}")
                question = quiz.questions.first()
                question.choices.update(is_correct=False)
                for choice in question.choices.all()[:n_correct]:
                    Choice.objects.filter(pk=choice.pk).update(is_correct=True)
                self.open(quiz, confirm="yes")
                quiz.refresh_from_db()
                self.assertEqual(quiz.status, "draft")

    def test_changelist_action_refuses_a_broken_quiz_and_opens_the_good_one(self):
        good, bad = self.draft(title="Good"), self.draft(title="Bad", n_questions=0)
        self.client.post(
            reverse("admin:quiz_quiz_changelist"),
            {"action": "open_now", "_selected_action": [good.pk, bad.pk]},
        )
        good.refresh_from_db()
        bad.refresh_from_db()
        self.assertEqual((good.status, bad.status), ("live", "draft"))

    def test_existing_attempts_need_a_confirmation(self):
        quiz = self.make_quiz("closed")
        self.attempt(self.make_user(), quiz, submit_at=self.now - minutes(100))
        resp = self.open(quiz)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "already has 1 attempt")
        self.assertContains(resp, "Delete all attempts")
        quiz.refresh_from_db()
        self.assertEqual(quiz.status, "closed")
        self.open(quiz, confirm="yes")
        quiz.refresh_from_db()
        self.assertEqual(quiz.status, "live")
        self.assertEqual(quiz.attempts.count(), 1)  # old results are kept, as the page said

    def test_changelist_action_asks_before_reopening_a_used_quiz(self):
        quiz = self.make_quiz("closed")
        self.attempt(self.make_user(), quiz, submit_at=self.now - minutes(100))
        data = {"action": "open_now", "_selected_action": [quiz.pk]}
        resp = self.client.post(reverse("admin:quiz_quiz_changelist"), data)
        self.assertEqual(resp.status_code, 200)
        quiz.refresh_from_db()
        self.assertEqual(quiz.status, "closed")
        self.client.post(reverse("admin:quiz_quiz_changelist"), {**data, "confirm": "yes"})
        quiz.refresh_from_db()
        self.assertEqual(quiz.status, "live")

    def test_opening_makes_a_hidden_workshop_visible_after_confirmation(self):
        hidden = Workshop.objects.create(name="Next batch", slug="next", is_active=False)
        quiz = self.draft(workshop=hidden)
        self.assertEqual(self.open(quiz).status_code, 200)
        hidden.refresh_from_db()
        self.assertFalse(hidden.is_active)
        self.open(quiz, confirm="yes")
        hidden.refresh_from_db()
        quiz.refresh_from_db()
        self.assertTrue(hidden.is_active)
        self.assertEqual(quiz.status, "live")

    def test_entry_quiz_warns_when_nobody_entered_or_entry_not_over(self):
        quiz = self.draft(entry_opens_at=self.now - minutes(30), entry_minutes=10)
        resp = self.open(quiz)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Nobody has entered")
        quiz.refresh_from_db()
        self.assertEqual(quiz.status, "draft")

        QuizEntry.objects.create(user=self.make_user(), quiz=quiz)
        Quiz.objects.filter(pk=quiz.pk).update(entry_opens_at=self.now - minutes(1))
        resp = self.open(quiz)
        self.assertContains(resp, "Entry is still open")

        Quiz.objects.filter(pk=quiz.pk).update(entry_opens_at=self.now - minutes(30))
        resp = self.open(quiz)  # entry over and somebody entered: nothing to ask
        self.assertEqual(resp.status_code, 302)
        quiz.refresh_from_db()
        self.assertEqual(quiz.status, "live")

    def test_open_now_only_shows_when_it_applies(self):
        live, draft = self.make_quiz("live"), self.draft()
        page = self.client.get(reverse("admin:quiz_quiz_change", args=[live.pk]))
        self.assertContains(page, self.quiz_url("close_now_detail", live))
        self.assertNotContains(page, self.quiz_url("open_now_detail", live))
        page = self.client.get(reverse("admin:quiz_quiz_change", args=[draft.pk]))
        self.assertContains(page, self.quiz_url("open_now_detail", draft))
        self.assertNotContains(page, self.quiz_url("close_now_detail", draft))


class CloseNowTests(StaffBase):
    def test_close_needs_confirmation_then_closes_and_keeps_the_window_length(self):
        quiz = self.make_quiz("live")
        student = self.make_user()
        working = self.attempt(student, quiz)
        url = self.quiz_url("close_now_detail", quiz)
        for resp in (self.client.get(url), self.client.post(url)):
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, "1 student is still answering")
        quiz.refresh_from_db()
        self.assertEqual(quiz.status, "live")

        self.client.post(url, {"confirm": "yes"})
        quiz.refresh_from_db()
        self.assertEqual(quiz.status, "closed")
        self.assertEqual(quiz.open_minutes, 30)
        self.assertLessEqual(quiz.closes_at, timezone.now())
        # the usual rules finish the attempt: time never past the (new) deadline
        working.quiz = quiz
        working.finalize()
        self.assertLessEqual(working.submitted_at, quiz.closes_at)

    def test_nothing_to_close_when_not_live(self):
        quiz = self.make_quiz("upcoming")
        before = quiz.opens_at
        resp = self.client.post(self.quiz_url("close_now_detail", quiz), {"confirm": "yes"})
        self.assertEqual(resp.status_code, 302)
        quiz.refresh_from_db()
        self.assertEqual(quiz.opens_at, before)


# --------------------------------------------------------------------------- pre-flight


class PreflightTests(StaffBase):
    def levels(self, quiz):
        quiz = Quiz.objects.select_related("workshop").get(pk=quiz.pk)
        return staff_views.quiz_checks(quiz)

    def has(self, quiz, level, fragment):
        return any(lv == level and fragment in text for lv, text in self.levels(quiz))

    def test_clean_published_quiz_is_ready(self):
        quiz = self.make_quiz("upcoming")
        self.assertEqual(self.levels(quiz), [])
        page = self.client.get(reverse("admin:quiz_quiz_change", args=[quiz.pk]))
        self.assertContains(page, "Ready.")

    def test_problems_are_listed(self):
        empty = self.make_quiz("upcoming", n_questions=0, title="Empty")
        self.assertTrue(self.has(empty, "error", "no questions"))

        quiz = self.make_quiz("upcoming", title="Broken", n_questions=3)
        q1, q2, q3 = quiz.questions.all()
        q1.choices.update(is_correct=False)
        q2.choices.update(is_correct=True)
        q3.choices.exclude(pk=self.right(q3).pk).delete()
        self.assertTrue(self.has(quiz, "error", "Question 1"))
        self.assertTrue(self.has(quiz, "error", "no correct answer"))
        self.assertTrue(self.has(quiz, "error", "3 correct answers"))
        self.assertTrue(self.has(quiz, "error", "only one choice"))

    def test_timing_and_publishing_warnings(self):
        quiz = self.make_quiz("draft", time_limit_minutes=40, open_minutes=30)
        self.assertTrue(self.has(quiz, "warning", "timer is 40 minutes"))
        self.assertTrue(self.has(quiz, "warning", "already passed"))
        self.assertTrue(self.has(quiz, "info", "Not published"))
        future = self.make_quiz("draft", opens_at=self.now + minutes(60), title="Future")
        self.assertFalse(self.has(future, "warning", "already passed"))
        self.workshop.is_active = False
        self.workshop.save()
        self.assertTrue(self.has(future, "warning", "hidden from students"))

    def test_entry_window_problems(self):
        opens = self.now + minutes(60)
        after_close = self.make_quiz("upcoming", title="A")
        Quiz.objects.filter(pk=after_close.pk).update(entry_opens_at=opens + minutes(31))
        self.assertTrue(self.has(after_close, "error", "after the quiz has closed"))

        zero = self.make_quiz("upcoming", title="B")
        Quiz.objects.filter(pk=zero.pk).update(entry_opens_at=self.now, entry_minutes=0)
        self.assertTrue(self.has(zero, "error", "0 minutes"))

        long = self.make_quiz("upcoming", title="C", entry_opens_at=self.now, entry_minutes=500)
        self.assertTrue(self.has(long, "warning", "until after the quiz closes"))

        missed = self.make_quiz(
            "upcoming", title="D", entry_opens_at=self.now - minutes(30), entry_minutes=10
        )
        self.assertTrue(self.has(missed, "warning", "no student entered"))
        QuizEntry.objects.create(user=self.make_user(), quiz=missed)
        self.assertFalse(self.has(missed, "warning", "no student entered"))

    def test_quiz_page_spells_out_the_day(self):
        quiz = self.make_quiz(
            "upcoming", entry_opens_at=self.now, entry_minutes=15, time_limit_minutes=4
        )
        quiz = Quiz.objects.select_related("workshop").get(pk=quiz.pk)
        summary = staff_views.day_summary(quiz)
        local = timezone.localtime
        self.assertIn(
            f"Entry {local(quiz.entry_opens_at):%H:%M} to {local(quiz.entry_closes_at):%H:%M}.",
            summary,
        )
        self.assertIn(f"Quiz {local(quiz.opens_at):%H:%M} to {local(quiz.closes_at):%H:%M}.", summary)
        self.assertIn("Each student gets 4 minutes.", summary)
        page = self.client.get(reverse("admin:quiz_quiz_change", args=[quiz.pk]))
        self.assertContains(page, "Each student gets 4 minutes.")
        self.assertContains(page, "0 entered")


# --------------------------------------------------------------------------- quiz form


def form_data(response):
    """What a browser would post back from an admin change page, nested inlines included."""
    data = {}

    def add_form(form):
        for name, field in form.fields.items():
            value = form.initial.get(name, field.initial)
            value = value() if callable(value) else value
            key = form.add_prefix(name)
            if hasattr(field.widget, "decompress") and hasattr(field.widget, "widgets"):
                for i, part in enumerate(field.widget.decompress(value)):
                    data[f"{key}_{i}"] = "" if part is None else str(part)
            elif isinstance(value, bool):
                if value:
                    data[key] = "on"
            elif value is not None:
                data[key] = str(getattr(value, "pk", value))

    def add_formset(formset):
        for name, value in formset.management_form.initial.items():
            data[f"{formset.prefix}-{name}"] = str(value)
        for form in formset.forms:
            add_form(form)
            for nested in getattr(form, "nested_formsets", []):
                add_formset(nested.formset)

    add_form(response.context["adminform"].form)
    for inline in response.context["inline_admin_formsets"]:
        add_formset(inline.formset)
    return data


class QuizFormTests(StaffBase):
    def test_answer_key_can_be_fixed_on_the_quiz_page(self):
        quiz = self.make_quiz("closed")
        question = quiz.questions.first()
        right, wrong = self.right(question), self.wrong(question)
        student = self.make_user()
        attempt = self.attempt(student, quiz, answers=[wrong], submit_at=self.now - minutes(100))
        self.assertEqual(attempt.score, 0)

        url = reverse("admin:quiz_quiz_change", args=[quiz.pk])
        data = form_data(self.client.get(url))
        flipped = 0
        for key in list(data):
            if key.endswith("-id") and "choices" in key:
                prefix = key[: -len("id")]
                if data[key] == str(right.pk):
                    data.pop(prefix + "is_correct", None)
                    flipped += 1
                elif data[key] == str(wrong.pk):
                    data[prefix + "is_correct"] = "on"
                    flipped += 1
        self.assertEqual(flipped, 2)
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.client.post(url, data)
        self.assertEqual(resp.status_code, 302, getattr(resp, "context", None))
        self.assertEqual(self.right(question).pk, wrong.pk)
        attempt.refresh_from_db()
        self.assertEqual(attempt.score, 1)  # regraded without a second step

    def test_blank_entry_minutes_falls_back_to_the_default(self):
        quiz = self.make_quiz("upcoming")
        url = reverse("admin:quiz_quiz_change", args=[quiz.pk])
        data = form_data(self.client.get(url))
        data["entry_minutes"] = ""
        resp = self.client.post(url, data)
        self.assertEqual(resp.status_code, 302, getattr(resp, "context", None))
        quiz.refresh_from_db()
        self.assertEqual(quiz.entry_minutes, 15)

    def test_entry_fields_are_on_the_quiz_and_workshop_forms(self):
        quiz = self.make_quiz("upcoming")
        page = self.client.get(reverse("admin:quiz_quiz_change", args=[quiz.pk]))
        self.assertContains(page, 'name="entry_opens_at_0"')
        self.assertContains(page, 'name="entry_minutes"')
        page = self.client.get(reverse("admin:quiz_workshop_change", args=[self.workshop.pk]))
        self.assertContains(page, "entry_opens_at_0")

    def test_question_list_flags_a_question_without_one_correct_answer(self):
        quiz = self.make_quiz("upcoming")
        quiz.questions.first().choices.update(is_correct=False)
        page = self.client.get(reverse("admin:quiz_question_changelist"))
        self.assertContains(page, "Needs fixing: has no correct answer marked")

    def test_groups_are_not_offered(self):
        self.assertNotContains(self.client.get(reverse("admin:index")), "/admin/auth/group/")


# --------------------------------------------------------------------------- entry


class EntryActionTests(StaffBase):
    def test_open_entry_now_is_one_click_on_a_published_quiz(self):
        quiz = self.make_quiz("upcoming", entry_opens_at=self.now + minutes(30), entry_minutes=10)
        resp = self.client.post(self.quiz_url("open_entry_detail", quiz))
        self.assertEqual(resp.status_code, 302)
        quiz.refresh_from_db()
        self.assertEqual(quiz.entry_status, "open")
        self.assertEqual(quiz.entry_minutes, 10)

    def test_open_entry_now_turns_entry_on_and_publishes_after_confirmation(self):
        quiz = self.make_quiz("draft", opens_at=self.now + minutes(60))
        self.assertFalse(quiz.requires_entry)
        url = self.quiz_url("open_entry_detail", quiz)
        resp = self.client.post(url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "publishes it")
        quiz.refresh_from_db()
        self.assertFalse(quiz.requires_entry)
        self.client.post(url, {"confirm": "yes"})
        quiz.refresh_from_db()
        self.assertEqual(quiz.entry_status, "open")
        self.assertTrue(quiz.is_published)
        self.assertEqual(quiz.status, "upcoming")  # the quiz itself has not opened

    def test_open_entry_asks_when_students_already_entered(self):
        quiz = self.make_quiz("upcoming", entry_opens_at=self.now - minutes(30), entry_minutes=10)
        QuizEntry.objects.create(user=self.make_user(), quiz=quiz)
        url = self.quiz_url("open_entry_detail", quiz)
        resp = self.client.post(url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "1 student has already entered")
        quiz.refresh_from_db()
        self.assertEqual(quiz.entry_status, "closed")
        self.client.post(url, {"confirm": "yes"})
        quiz.refresh_from_db()
        self.assertEqual(quiz.entry_status, "open")
        self.assertEqual(quiz.entries.count(), 1)

    def test_open_entry_refused_when_the_quiz_time_has_passed(self):
        quiz = self.make_quiz("closed")
        resp = self.client.post(self.quiz_url("open_entry_detail", quiz), {"confirm": "yes"})
        self.assertEqual(resp.status_code, 302)
        quiz.refresh_from_db()
        self.assertFalse(quiz.requires_entry)

    def test_close_entry_now(self):
        quiz = self.make_quiz("upcoming", entry_opens_at=self.now - minutes(1), entry_minutes=10)
        url = self.quiz_url("close_entry_detail", quiz)
        resp = self.client.post(url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Entry for this quiz is over.")
        quiz.refresh_from_db()
        self.assertEqual(quiz.entry_status, "open")
        self.client.post(url, {"confirm": "yes"})
        quiz.refresh_from_db()
        self.assertEqual(quiz.entry_status, "closed")
        self.assertEqual(quiz.entry_minutes, 10)
        self.assertEqual(quiz.status, "upcoming")

    def test_clear_entries_keeps_attempts_and_reset_keeps_entries(self):
        quiz = self.make_quiz("live", entry_opens_at=self.now - minutes(30), entry_minutes=10)
        student = self.make_user()
        QuizEntry.objects.create(user=student, quiz=quiz)
        self.attempt(student, quiz, submit_at=self.now)

        self.client.post(self.quiz_url("reset_detail", quiz), {"confirm": "yes"})
        self.assertEqual((quiz.attempts.count(), quiz.entries.count()), (0, 1))

        self.attempt(student, quiz, submit_at=self.now)
        url = self.quiz_url("clear_entries_detail", quiz)
        self.assertEqual(self.client.post(url).status_code, 200)
        self.assertEqual(quiz.entries.count(), 1)
        self.client.post(url, {"confirm": "yes"})
        self.assertEqual((quiz.attempts.count(), quiz.entries.count()), (1, 0))

    def test_clear_entries_changelist_action(self):
        quiz = self.make_quiz("upcoming", entry_opens_at=self.now, entry_minutes=10)
        QuizEntry.objects.create(user=self.make_user(), quiz=quiz)
        data = {"action": "clear_entries", "_selected_action": [quiz.pk]}
        resp = self.client.post(reverse("admin:quiz_quiz_changelist"), data)
        self.assertContains(resp, "Clear entries?")
        self.assertEqual(quiz.entries.count(), 1)
        self.client.post(reverse("admin:quiz_quiz_changelist"), {**data, "confirm": "yes"})
        self.assertEqual(quiz.entries.count(), 0)

    def test_organiser_can_add_a_late_student_by_hand(self):
        quiz = self.make_quiz("upcoming", entry_opens_at=self.now - minutes(30), entry_minutes=10)
        late = self.make_user("late@example.com", "Late Lal")
        self.assertEqual(self.client.get(reverse("admin:quiz_quizentry_add")).status_code, 200)
        resp = self.client.post(
            reverse("admin:quiz_quizentry_add"), {"user": late.pk, "quiz": quiz.pk}
        )
        self.assertEqual(resp.status_code, 302)
        entry = QuizEntry.objects.get(user=late, quiz=quiz)
        page = self.client.get(reverse("admin:quiz_quizentry_changelist"), {"q": "late lal"})
        self.assertContains(page, "late@example.com")
        resp = self.client.post(
            reverse("admin:quiz_quizentry_delete", args=[entry.pk]), {"post": "yes"}
        )
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(QuizEntry.objects.exists())

    def test_entries_list_does_not_query_per_row(self):
        quiz = self.make_quiz("upcoming", entry_opens_at=self.now, entry_minutes=10)

        def count():
            with CaptureQueriesContext(connection) as ctx:
                self.client.get(reverse("admin:quiz_quizentry_changelist"))
            return len(ctx)

        QuizEntry.objects.create(user=self.make_user("a@example.com"), quiz=quiz)
        before = count()
        for i in range(8):
            QuizEntry.objects.create(user=self.make_user(f"e{i}@example.com"), quiz=quiz)
        self.assertEqual(count(), before)


# --------------------------------------------------------------------------- workshops


class WorkshopToolsTests(StaffBase):
    def test_duplicate_copies_entry_settings_but_never_entries(self):
        quiz = self.make_quiz("closed", entry_opens_at=self.now - minutes(200), entry_minutes=12)
        student = self.make_user()
        QuizEntry.objects.create(user=student, quiz=quiz)
        self.attempt(student, quiz, submit_at=self.now - minutes(100))
        copy = duplicate_workshop(self.workshop)
        new_quiz = copy.quizzes.get()
        self.assertEqual(new_quiz.entry_opens_at, quiz.entry_opens_at)
        self.assertEqual(new_quiz.entry_minutes, 12)
        self.assertEqual(new_quiz.entries.count(), 0)
        self.assertEqual(new_quiz.attempts.count(), 0)

    def test_duplicate_button_asks_then_leads_to_the_dates(self):
        self.make_quiz("closed")
        url = self.workshop_url("duplicate_detail")
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(Workshop.objects.count(), 1)
        resp = self.client.post(url)
        copy = Workshop.objects.get(slug="genai-workshop-copy")
        self.assertRedirects(
            resp, self.workshop_url("shift_dates_detail", copy), fetch_redirect_response=False
        )
        self.assertFalse(copy.is_active)

    def test_shift_dates_moves_untaken_quizzes_and_their_entry_times(self):
        local = timezone.localtime
        day1 = self.make_quiz("closed", title="Taken", day=1)
        self.attempt(self.make_user(), day1, submit_at=self.now - minutes(100))
        day2 = self.make_quiz(
            "upcoming", title="Two", day=2, opens_at=self.now + timedelta(days=1),
            entry_opens_at=self.now + timedelta(days=1) - minutes(50),
        )
        day3 = self.make_quiz("upcoming", title="Three", day=3, opens_at=self.now + timedelta(days=3))
        entered = self.make_quiz("upcoming", title="Entered", day=4, opens_at=self.now + timedelta(days=4))
        QuizEntry.objects.create(user=self.make_user("e@example.com"), quiz=entered)
        old = {q.pk: (q.opens_at, q.entry_opens_at) for q in (day1, day2, day3, entered)}

        url = self.workshop_url("shift_dates_detail")
        page = self.client.get(url)
        self.assertContains(page, "Two")
        self.assertContains(page, "2 quizzes that students have already taken")

        target = local(day2.opens_at).date() + timedelta(days=30)
        resp = self.client.post(url, {"first_date": target.isoformat()})
        self.assertEqual(resp.status_code, 302)
        for quiz in (day1, day2, day3, entered):
            quiz.refresh_from_db()
        self.assertEqual((day1.opens_at, entered.opens_at), (old[day1.pk][0], old[entered.pk][0]))
        self.assertEqual(day2.opens_at, old[day2.pk][0] + timedelta(days=30))
        self.assertEqual(day2.entry_opens_at, old[day2.pk][1] + timedelta(days=30))
        self.assertEqual(day3.opens_at, old[day3.pk][0] + timedelta(days=30))  # gap kept
        self.assertIsNone(day3.entry_opens_at)
        self.assertEqual(local(day2.opens_at).date(), target)

    def test_shift_dates_sets_the_start_date_of_a_fresh_copy(self):
        self.make_quiz("upcoming")
        copy = duplicate_workshop(self.workshop)
        target = timezone.localdate() + timedelta(days=45)
        self.client.post(
            self.workshop_url("shift_dates_detail", copy), {"first_date": target.isoformat()}
        )
        copy.refresh_from_db()
        self.assertEqual(copy.starts_on, target)
        self.assertEqual(timezone.localtime(copy.quizzes.get().opens_at).date(), target)

    def test_shift_dates_needs_a_date(self):
        quiz = self.make_quiz("upcoming")
        resp = self.client.post(self.workshop_url("shift_dates_detail"), {"first_date": ""})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Choose a date.")
        self.assertEqual(Quiz.objects.get(pk=quiz.pk).opens_at, quiz.opens_at)


# --------------------------------------------------------------------------- import


class ImportTests(StaffBase):
    def setUp(self):
        super().setUp()
        self.quiz = self.make_quiz("draft", n_questions=0)
        self.url_ = self.quiz_url("import_detail", self.quiz)

    def test_page_shows_how_many_questions_there_are(self):
        self.add_question(self.quiz, text="Existing?")
        self.assertContains(self.client.get(self.url_), "This quiz has 1 question now")

    def test_check_shows_the_preview_and_saves_nothing(self):
        resp = self.client.post(self.url_, {"text": GOOD, "_check": "1"})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.context["ready"])
        self.assertEqual([p["text"] for p in resp.context["preview"]], ["Capital of Nepal?", "2 + 2?"])
        self.assertContains(resp, "Kathmandu (correct answer)")
        self.assertContains(resp, "Import 2 questions")
        self.assertEqual(Question.objects.count(), 0)

    def test_import_commits(self):
        resp = self.client.post(self.url_, {"text": GOOD, "_import": "1"})
        self.assertRedirects(
            resp, reverse("admin:quiz_quiz_change", args=[self.quiz.pk]), fetch_redirect_response=False
        )
        first, second = self.quiz.questions.all()
        self.assertEqual((first.order, second.order), (1, 2))
        self.assertEqual(first.explanation, "It is.")
        self.assertEqual(self.right(second).text, "4")

    def test_errors_point_at_lines_and_keep_the_text(self):
        text = "stray\nQ: two right?\n* a\n* b\n\nQ: fine?\n* y\n- n"
        resp = self.client.post(self.url_, {"text": text, "_import": "1"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(Question.objects.count(), 0)
        errors = resp.context["errors"]
        self.assertEqual([e["line"] for e in errors], [1, 2])
        self.assertEqual([e["source"] for e in errors], ["stray", "Q: two right?"])
        self.assertContains(resp, "Line 2")
        self.assertContains(resp, "Nothing was imported")
        self.assertEqual(resp.context["form"]["text"].value(), text)
        self.assertNotContains(resp, "Import 2 questions")

    def test_empty_paste_is_a_form_error(self):
        resp = self.client.post(self.url_, {"text": "  ", "_check": "1"})
        self.assertContains(resp, "Paste at least one question.")

    def test_duplicates_of_existing_questions_are_flagged(self):
        self.add_question(self.quiz, text="capital of  nepal?")
        resp = self.client.post(self.url_, {"text": GOOD, "_check": "1"})
        self.assertEqual([p["duplicate"] for p in resp.context["preview"]], [True, False])
        self.assertContains(resp, "Already in this quiz")
        resp = self.client.post(self.url_, {"text": GOOD, "_check": "1", "replace": "on"})
        self.assertEqual([p["duplicate"] for p in resp.context["preview"]], [False, False])

    def test_replace_swaps_the_questions(self):
        self.add_question(self.quiz, text="Old?")
        self.client.post(self.url_, {"text": GOOD, "_import": "1", "replace": "on"})
        self.assertEqual(
            list(self.quiz.questions.values_list("text", flat=True)), ["Capital of Nepal?", "2 + 2?"]
        )

    def test_old_address_still_answers_and_points_to_the_new_page(self):
        resp = self.client.get(reverse("import_questions", args=[self.quiz.pk]))
        self.assertContains(resp, self.url_)


# --------------------------------------------------------------------------- exports


class ExportTests(StaffBase):
    def setUp(self):
        super().setUp()
        self.quiz = self.make_quiz("closed", entry_opens_at=self.now - minutes(200))
        self.q1, self.q2 = self.quiz.questions.all()

    def taker(self, email, name, answers, ms, entered=True):
        user = self.make_user(email, name)
        if entered:
            QuizEntry.objects.create(user=user, quiz=self.quiz)
        a = self.attempt(user, self.quiz, answers=answers, submit_at=self.now - minutes(100))
        Attempt.objects.filter(pk=a.pk).update(duration_ms=ms)
        return user

    def test_quiz_csv_contents(self):
        both = [self.right(self.q1), self.right(self.q2)]
        self.taker("sita@example.com", "सीता गुरुङ", both, 30_040)
        self.taker("ram@example.com", "Ram", both, 30_010)  # same time as shown: tie
        self.taker("slow@example.com", "Slow", both, 45_000, entered=False)
        self.taker("half@example.com", "=HYPERLINK(1)", [self.right(self.q1), self.wrong(self.q2)], 9_000)
        staff_attempt = self.attempt(self.staff, self.quiz, answers=both, submit_at=self.now - minutes(100))
        absent = self.make_user("absent@example.com", "Absent")
        QuizEntry.objects.create(user=absent, quiz=self.quiz)

        resp = self.client.get(self.quiz_url("export_detail", self.quiz))
        self.assertEqual(resp["Content-Type"], "text/csv; charset=utf-8")
        self.assertIn("attachment", resp["Content-Disposition"])
        self.assertTrue(resp.content.startswith(b"\xef\xbb\xbf"))
        rows = parse_csv(resp)
        header, body = rows[0], rows[1:]
        self.assertEqual(
            header[:10],
            ["Rank", "Name", "Email", "Phone", "Score", "Out of", "Time taken (seconds)",
             "Entered (Nepal time)", "Started (Nepal time)", "Submitted (Nepal time)"],
        )
        self.assertEqual(header[10:], [f"Q1: {self.q1.text}", f"Q2: {self.q2.text}"])
        # score, then time; equal score and shown time share a rank and the next one skips
        self.assertEqual([r[0] for r in body], ["1", "1", "3", "4", ""])
        self.assertEqual({body[0][1], body[1][1]}, {"सीता गुरुङ", "Ram"})
        self.assertEqual(body[2][1:7], ["Slow", "slow@example.com", "", "2", "2", "45.0"])
        self.assertEqual(body[2][7], "")  # did not go through entry
        self.assertNotEqual(body[0][7], "")
        self.assertEqual(body[3][1], "'=HYPERLINK(1)")  # not run as a formula by Excel
        self.assertEqual(body[3][10:], [f"Correct: {self.right(self.q1).text}", f"Wrong: {self.wrong(self.q2).text}"])
        self.assertEqual(body[4][1:3], ["Absent", "absent@example.com"])
        self.assertEqual(body[4][9], "entered, did not take the quiz")
        emails = [r[2] for r in body]
        self.assertNotIn(self.staff.email, emails)
        self.assertTrue(Attempt.objects.filter(pk=staff_attempt.pk).exists())

    def test_students_still_answering_are_listed_without_a_rank(self):
        live = self.make_quiz("live", title="Live")
        q1, _ = live.questions.all()
        self.attempt(self.make_user("working@example.com", "Working"), live, answers=[self.wrong(q1)])
        row = quiz_results_rows(live)[1]
        self.assertEqual(row[:3], ["", "Working", "working@example.com"])
        self.assertEqual(row[9], "still answering")
        self.assertEqual(row[10:], [f"Wrong: {self.wrong(q1).text}", "Not answered"])

    def test_times_are_nepal_time(self):
        self.taker("a@example.com", "A", [], 1_000)
        row = quiz_results_rows(self.quiz)[1]
        attempt = Attempt.objects.get(user__username="a@example.com")
        self.assertEqual(row[8], timezone.localtime(attempt.started_at).strftime("%Y-%m-%d %H:%M:%S"))

    def test_changelist_action_exports_one_quiz_only(self):
        other = self.make_quiz("closed", title="Other")
        url = reverse("admin:quiz_quiz_changelist")
        resp = self.client.post(url, {"action": "export_results", "_selected_action": [self.quiz.pk]})
        self.assertEqual(resp["Content-Type"], "text/csv; charset=utf-8")
        resp = self.client.post(
            url, {"action": "export_results", "_selected_action": [self.quiz.pk, other.pk]}
        )
        self.assertEqual(resp.status_code, 302)

    def test_workshop_csv_contents(self):
        second = self.make_quiz("closed", title="Second", day=2)
        draft = self.make_quiz("draft", title="Hidden", day=3)
        elsewhere = self.make_quiz(
            "closed", title="Elsewhere", workshop=Workshop.objects.create(name="Other", slug="other")
        )
        asha = self.make_user("asha@example.com", "आशा राई")
        bina = self.make_user("bina@example.com", "Bina")
        chandra = self.make_user("chandra@example.com", "Chandra")
        self.scored(asha, self.quiz, 2, 20_000)
        self.scored(asha, second, 1, 5_000)
        self.scored(bina, self.quiz, 3, 15_020)
        self.scored(chandra, self.quiz, 3, 15_040)
        self.scored(asha, draft, 9, 1)
        self.scored(asha, elsewhere, 9, 1)
        self.scored(self.staff, self.quiz, 9, 1)

        rows = parse_csv(self.client.get(self.workshop_url("export_detail")))
        self.assertEqual(
            rows[0],
            ["Rank", "Name", "Email", "Phone", "Total score", "Total time (seconds)", "Quizzes taken",
             f"Day 1: {self.quiz.title}", "Day 2: Second"],
        )
        body = rows[1:]
        self.assertEqual([r[0] for r in body], ["1", "1", "3"])
        self.assertEqual({body[0][1], body[1][1]}, {"Bina", "Chandra"})
        self.assertEqual(body[2], ["3", "आशा राई", "asha@example.com", "", "3", "25.0", "2", "2", "1"])
        self.assertEqual(body[0][4:], ["3", "15.0", "1", "3", ""])
        self.assertEqual(len(workshop_results_rows(self.workshop)), 4)


# --------------------------------------------------------------------------- cache


@override_settings(LEADERBOARD_CACHE_SECONDS=60)
class CacheClearedOnDeleteTests(StaffBase):
    def setUp(self):
        super().setUp()
        self.quiz = self.make_quiz("closed")
        self.student = self.make_user("asha@example.com", "Asha Rai")
        self.done = self.attempt(self.student, self.quiz, submit_at=self.now - minutes(100))
        self.keys = [leaderboard_cache_key(self.quiz.pk), standings_cache_key(self.workshop.pk)]

    def warm(self):
        self.client.get(reverse("quiz_leaderboard", args=[self.quiz.pk]))
        self.client.get(reverse("workshop_leaderboard", args=[self.workshop.slug]))
        for key in self.keys:
            self.assertIsNotNone(cache.get(key), key)

    def assert_cold(self):
        for key in self.keys:
            self.assertIsNone(cache.get(key), key)
        board = self.client.get(reverse("quiz_leaderboard", args=[self.quiz.pk]))
        self.assertNotContains(board, "Asha Rai")

    def test_deleting_one_attempt(self):
        self.warm()
        self.client.post(reverse("admin:quiz_attempt_delete", args=[self.done.pk]), {"post": "yes"})
        self.assertFalse(Attempt.objects.exists())
        self.assert_cold()

    def test_delete_selected_attempts(self):
        self.warm()
        self.client.post(
            reverse("admin:quiz_attempt_changelist"),
            {"action": "delete_selected", "_selected_action": [self.done.pk], "post": "yes"},
        )
        self.assertFalse(Attempt.objects.exists())
        self.assert_cold()

    def test_deleting_the_student(self):
        self.warm()
        self.client.post(reverse("admin:auth_user_delete", args=[self.student.pk]), {"post": "yes"})
        self.assertFalse(Attempt.objects.exists())
        self.assert_cold()

    def test_delete_selected_students(self):
        self.warm()
        self.client.post(
            reverse("admin:auth_user_changelist"),
            {"action": "delete_selected", "_selected_action": [self.student.pk], "post": "yes"},
        )
        self.assertFalse(User.objects.filter(pk=self.student.pk).exists())
        self.assert_cold()

    def test_delete_all_attempts_button(self):
        self.warm()
        self.client.post(self.quiz_url("reset_detail", self.quiz), {"confirm": "yes"})
        self.assert_cold()


# --------------------------------------------------------------------------- lists and people


class ListsTests(StaffBase):
    def test_attempt_list_shows_status_and_filters(self):
        quiz = self.make_quiz("live")
        done, working = self.make_user("d@example.com", "Done"), self.make_user("w@example.com", "Work")
        self.attempt(done, quiz, submit_at=self.now)
        self.attempt(working, quiz)
        url = reverse("admin:quiz_attempt_changelist")
        page = self.client.get(url)
        self.assertContains(page, "Submitted")
        self.assertContains(page, "In progress")
        only = self.client.get(url, {"status": "open"})
        self.assertEqual([a.user for a in only.context["cl"].result_list], [working])
        by_email = self.client.get(url, {"q": "d@example"})
        self.assertEqual([a.user for a in by_email.context["cl"].result_list], [done])

    def test_student_page_lists_their_quizzes(self):
        quiz = self.make_quiz("closed", title="Tokens and prompts")
        student = self.make_user("asha@example.com", "Asha Rai")
        attempt = self.scored(student, quiz, 4, 61_000)
        page = self.client.get(reverse("admin:auth_user_change", args=[student.pk]))
        self.assertContains(page, "Tokens and prompts")
        self.assertContains(page, "4 / 10")
        self.assertContains(page, reverse("admin:quiz_attempt_change", args=[attempt.pk]))

    def test_student_added_by_hand_logs_in_with_a_lower_case_email(self):
        resp = self.client.post(
            reverse("admin:auth_user_add"),
            {"username": "New.Student@Example.com", "password1": "long-pass-123", "password2": "long-pass-123",
             "usable_password": "true",
             # the phone inline's own hidden fields, as the add page sends them (no phone typed)
             "profile-TOTAL_FORMS": "0", "profile-INITIAL_FORMS": "0",
             "profile-MIN_NUM_FORMS": "0", "profile-MAX_NUM_FORMS": "1"},
        )
        self.assertEqual(resp.status_code, 302, getattr(resp, "context", None) and resp.context["adminform"].errors)
        user = User.objects.get(username="new.student@example.com")
        self.assertEqual(user.email, "new.student@example.com")


# --------------------------------------------------------------------------- dashboard


class DashboardTests(StaffBase):
    def get(self):
        return self.client.get(reverse("admin:index"))

    def test_loads_with_no_workshops(self):
        Workshop.objects.all().delete()
        resp = self.get()
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "No active workshop")
        self.assertEqual(resp.context["today"]["workshops"], [])

    def test_live_quiz_comes_first_with_counts_and_actions(self):
        other = Workshop.objects.create(
            name="Newer workshop", slug="newer", starts_on=timezone.localdate() + timedelta(days=5)
        )
        self.make_quiz("upcoming", workshop=other, title="Later quiz")
        Workshop.objects.create(name="Hidden one", slug="hidden", is_active=False)
        live = self.make_quiz("live", title="Live quiz")
        self.attempt(self.make_user("a@example.com"), live, submit_at=self.now)
        self.attempt(self.make_user("b@example.com"), live)
        self.attempt(self.staff, live)  # a staff test run is not counted

        resp = self.get()
        data = resp.context["today"]
        self.assertEqual([w.pk for w in data["workshops"]], [self.workshop.pk, other.pk])
        self.assertEqual(data["hidden"], 1)
        row = data["live"][0]
        self.assertEqual((row.n_started, row.n_submitted, row.n_working), (2, 1, 1))
        self.assertContains(resp, "Live now")
        self.assertContains(resp, 'http-equiv="refresh"')
        self.assertContains(resp, self.quiz_url("close_now_detail", live))
        self.assertContains(resp, self.quiz_url("leaderboard_detail", live))
        self.assertNotContains(resp, "Hidden one")
        self.assertEqual(live_badge(None), "1 live")

    def test_open_entry_is_as_prominent_as_a_live_quiz(self):
        quiz = self.make_quiz("upcoming", entry_opens_at=self.now - minutes(1), entry_minutes=10)
        QuizEntry.objects.create(user=self.make_user(), quiz=quiz)
        QuizEntry.objects.create(user=self.staff, quiz=quiz)
        resp = self.get()
        row = resp.context["today"]["entering"][0]
        self.assertEqual(row.n_entered, 1)
        self.assertContains(resp, "Entry open now")
        self.assertContains(resp, "<b>1</b> student entered")
        self.assertContains(resp, self.quiz_url("close_entry_detail", quiz))

    def test_rows_show_problems_and_only_offer_open_when_it_can_work(self):
        good = self.make_quiz("upcoming", title="Good")
        empty = self.make_quiz("upcoming", title="Empty", n_questions=0)
        broken = self.make_quiz("upcoming", title="Broken")
        broken.questions.first().choices.update(is_correct=False)
        resp = self.get()
        rows = {q.title: q for q in resp.context["today"]["workshops"][0].quiz_rows}
        self.assertTrue(rows["Good"].can_open and rows["Good"].is_next)
        self.assertFalse(rows["Empty"].can_open)
        self.assertEqual(rows["Broken"].n_broken, 1)
        self.assertContains(resp, f'action="{self.quiz_url("open_now_detail", good)}"')
        self.assertNotContains(resp, f'action="{self.quiz_url("open_now_detail", empty)}"')
        self.assertNotContains(resp, f'action="{self.quiz_url("open_now_detail", broken)}"')
        self.assertContains(resp, "1 needs fixing")
        self.assertNotContains(resp, 'http-equiv="refresh"')

    def test_query_count_does_not_grow_with_workshops_quizzes_or_students(self):
        def count():
            with CaptureQueriesContext(connection) as ctx:
                data = today()
            return len(ctx), data

        self.make_quiz("live")
        before, _ = count()
        for w in range(4):
            workshop = Workshop.objects.create(name=f"W{w}", slug=f"w{w}")
            for d in range(5):
                quiz = self.make_quiz("closed", workshop=workshop, day=d + 1, title=f"Q{w}{d}")
                for s in range(3):
                    user = self.make_user(f"s{w}{d}{s}@example.com")
                    self.attempt(user, quiz, submit_at=self.now - minutes(100))
                    QuizEntry.objects.create(user=user, quiz=quiz)
        after, data = count()
        self.assertEqual(after, before)
        self.assertLessEqual(after, 6)
        self.assertEqual(len(data["workshops"]), 5)
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(self.get().status_code, 200)
        self.assertLessEqual(len(ctx), 15)


