from datetime import timedelta
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError

from .base import next_phone
from django.test import TestCase
from django.utils import timezone

from quiz.models import Attempt, Quiz, Workshop


def run(**kw):
    out = StringIO()
    call_command("seed_final", stdout=out, **kw)
    return out.getvalue()


class SeedFinalTests(TestCase):
    def test_creates_three_days_with_entry_and_quiz_times(self):
        run(date="2026-12-18", start="15:00")
        ws = Workshop.objects.get(slug="genai-workshop")
        self.assertTrue(ws.is_active)
        quizzes = list(ws.quizzes.order_by("day"))
        self.assertEqual([q.day for q in quizzes], [1, 2, 3])
        for i, q in enumerate(quizzes):
            entry = timezone.localtime(q.entry_opens_at)
            opens = timezone.localtime(q.opens_at)
            self.assertEqual((entry.day, entry.hour, entry.minute), (18 + i, 15, 0))
            self.assertEqual(opens - entry, timedelta(minutes=54))
            self.assertEqual(q.entry_minutes, 30)
            self.assertTrue(q.is_published)
            self.assertEqual(q.questions.count(), 5)
            for question in q.questions.all():
                self.assertEqual(question.choices.filter(is_correct=True).count(), 1)

    def test_rerun_replaces_and_does_not_duplicate(self):
        run(date="2026-12-18", start="15:00")
        run(date="2026-12-19", start="10:30", entry_minutes=0)
        self.assertEqual(Quiz.objects.filter(workshop__slug="genai-workshop").count(), 3)
        self.assertFalse(Quiz.objects.filter(entry_opens_at__isnull=False).exists())

    def test_refuses_when_students_have_results_unless_reset(self):
        run(date="2026-12-18", start="15:00")
        user = get_user_model().objects.create_user(username="s@example.com", password="secret123")
        Attempt.objects.create(user=user, quiz=Quiz.objects.first())
        with self.assertRaises(CommandError):
            run(date="2026-12-18", start="16:00")
        run(date="2026-12-18", start="16:00", reset=True)
        self.assertEqual(Attempt.objects.count(), 0)
        self.assertTrue(get_user_model().objects.filter(username="s@example.com").exists())

    def test_only_hides_other_workshops_and_keeps_demo(self):
        other = Workshop.objects.create(name="Other", slug="other", is_active=True)
        call_command("seed_demo", stdout=StringIO())
        run(date="2026-12-18", start="15:00", only=True)
        other.refresh_from_db()
        self.assertFalse(other.is_active)
        self.assertEqual(list(Workshop.objects.filter(is_active=True).values_list("slug", flat=True)), ["genai-workshop"])
        self.assertTrue(Workshop.objects.filter(slug__startswith="demo-").exists())
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertContains(self.client.get("/"), "LLM applications")

    def test_bad_arguments(self):
        for kw in ({"start": "3pm"}, {"date": "18-12"}, {"start": "15:00", "entry_minutes": 60}):
            with self.assertRaises(CommandError):
                run(**kw)

    def test_if_empty_leaves_an_existing_workshop_alone(self):
        run(date="2026-12-18", start="15:00")
        Quiz.objects.filter(day=1).update(title="Edited in admin")
        out = run(if_empty=True, demo=True, only=True, start="09:00")
        self.assertIn("left unchanged", out)
        self.assertTrue(Quiz.objects.filter(title="Edited in admin").exists())
        self.assertFalse(Workshop.objects.filter(slug__startswith="demo-").exists())

    def test_first_start_with_demo_hides_the_demo_workshops(self):
        run(if_empty=True, demo=True, only=True, start="15:00")
        self.assertTrue(Workshop.objects.filter(slug__startswith="demo-").exists())
        self.assertEqual(list(Workshop.objects.filter(is_active=True).values_list("slug", flat=True)), ["genai-workshop"])

    def test_defaults_are_8pm_with_entry_until_half_past(self):
        run(date="2026-12-18")
        q = Quiz.objects.get(day=2)
        entry, closes, opens = (timezone.localtime(t) for t in (q.entry_opens_at, q.entry_closes_at, q.opens_at))
        self.assertEqual((entry.day, entry.hour, entry.minute), (19, 20, 0))
        self.assertEqual((closes.hour, closes.minute), (20, 30))
        self.assertEqual((opens.hour, opens.minute), (20, 54))


class SafeNextTests(TestCase):
    def test_junk_next_value_is_ignored_on_signup_and_login(self):
        r = self.client.post("/signup/", {"full_name": "A B", "email": "n@example.com", "phone": next_phone(), "password": "secret123", "next": "NotAPath"})
        self.assertRedirects(r, "/", fetch_redirect_response=False)
        self.client.post("/logout/")
        r = self.client.post("/login/", {"username": "n@example.com", "password": "secret123", "next": "NotAPath"})
        self.assertEqual(r.status_code, 302)
        r = self.client.post("/login/?next=NotAPath", {"username": "n@example.com", "password": "secret123"})
        self.assertEqual(r.status_code, 302)
