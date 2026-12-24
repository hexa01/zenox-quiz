"""Tests for `manage.py seed_demo` (the demo workshops, students and results)."""
from datetime import timedelta
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db.models import Count, Q
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from ..management.commands.seed_demo import LOGIN_EMAIL, LOGIN_PASSWORD, demo_users
from ..models import Answer, Attempt, Choice, Question, Quiz, Workshop

User = get_user_model()


def seed(*args):
    out = StringIO()
    call_command("seed_demo", *args, stdout=out)
    return out.getvalue()


def snapshot():
    """Everything that should be identical between two runs (ids and dates left out)."""
    return {
        "quizzes": list(
            Quiz.objects.filter(workshop__slug__startswith="demo-")
            .order_by("workshop__slug", "day", "title")
            .values_list("workshop__slug", "day", "title", "is_published")
        ),
        "choices": list(
            Choice.objects.filter(question__quiz__workshop__slug__startswith="demo-")
            .order_by("question__quiz__workshop__slug", "question__quiz__title", "question__order", "id")
            .values_list("question__text", "text", "is_correct")
        ),
        "attempts": list(
            Attempt.objects.filter(quiz__workshop__slug__startswith="demo-")
            .order_by("quiz__workshop__slug", "quiz__title", "user__username")
            .values_list("quiz__title", "user__username", "score", "max_score", "duration_ms")
        ),
    }


class SeedDemoTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        # Real data that must survive everything the command does.
        cls.real_workshop = Workshop.objects.get(slug="genai-workshop")
        cls.real_quiz = Quiz.objects.create(
            workshop=cls.real_workshop, title="Real quiz", is_published=True,
            opens_at=timezone.now() - timedelta(days=1),
        )
        question = Question.objects.create(quiz=cls.real_quiz, text="Real question?")
        cls.real_choice = Choice.objects.create(question=question, text="Yes", is_correct=True)
        Choice.objects.create(question=question, text="No")
        cls.real_user = User.objects.create_user(
            username="real@example.com", email="real@example.com", password="x", first_name="Real"
        )
        # Looks a little like a demo address, but is not one.
        cls.lookalike = User.objects.create_user(
            username="demo-fan@example.com", email="demo-fan@example.com", password="x"
        )
        cls.staff = User.objects.create_user(username="boss", password="x", is_staff=True)
        cls.real_attempt = Attempt.objects.create(
            user=cls.real_user, quiz=cls.real_quiz, started_at=cls.real_quiz.opens_at,
            submitted_at=cls.real_quiz.opens_at + timedelta(seconds=30), duration_ms=30_000,
            score=1, max_score=1,
        )
        Answer.objects.create(attempt=cls.real_attempt, question=question, choice=cls.real_choice)
        cls.output = seed("--with-login")  # the tests below log in as the demo student

    def setUp(self):
        cache.clear()

    def demo_quizzes(self, slug):
        return Quiz.objects.filter(workshop__slug=slug)

    # ---- what gets created ----

    def test_six_workshops_with_expected_states(self):
        slugs = set(Workshop.objects.filter(slug__startswith="demo-").values_list("slug", flat=True))
        self.assertEqual(
            slugs,
            {"demo-web-dev", "demo-data-ai", "demo-cloud-devops", "demo-mobile",
             "demo-computer-fundamentals", "demo-archived"},
        )

        def statuses(slug):
            return [q.status for q in self.demo_quizzes(slug).order_by("day", "opens_at")]

        self.assertEqual(statuses("demo-web-dev"), ["closed"] * 5)
        self.assertEqual(
            statuses("demo-data-ai"), ["closed", "closed", "live", "upcoming", "upcoming", "upcoming"]
        )
        self.assertEqual(statuses("demo-cloud-devops"), ["upcoming"] * 3 + ["draft"])
        self.assertEqual(statuses("demo-mobile"), ["closed"] * 6 + ["upcoming"] * 3)
        self.assertEqual(statuses("demo-computer-fundamentals"), ["closed"])
        self.assertFalse(Workshop.objects.get(slug="demo-archived").is_active)
        self.assertTrue(
            Workshop.objects.exclude(slug="demo-archived").filter(slug__startswith="demo-", is_active=True).count() == 5
        )

    def test_volume_and_shape(self):
        def submitted(slug):
            return Attempt.objects.filter(quiz__workshop__slug=slug, submitted_at__isnull=False)

        # Web dev: about 60 students, most days attended, nobody on every leaderboard twice.
        web_students = submitted("demo-web-dev").values("user").distinct().count()
        self.assertGreaterEqual(web_students, 55)
        for quiz in self.demo_quizzes("demo-web-dev"):
            self.assertGreaterEqual(quiz.attempts.count(), 40)
            self.assertLess(quiz.attempts.count(), web_students + 1)

        # Data & AI: the live quiz has people who submitted and people still answering.
        live = self.demo_quizzes("demo-data-ai").get(day=3)
        self.assertTrue(live.is_live)
        self.assertGreater(live.closes_at, timezone.now() + timedelta(hours=2, minutes=50))
        self.assertEqual(live.attempts.filter(submitted_at__isnull=False).count(), 25)
        self.assertEqual(live.attempts.filter(submitted_at__isnull=True).count(), 8)
        self.assertTrue(Answer.objects.filter(attempt__quiz=live, attempt__submitted_at__isnull=True).exists())

        # Upcoming and draft quizzes have nobody in them.
        self.assertFalse(Attempt.objects.filter(quiz__workshop__slug="demo-cloud-devops").exists())
        for quiz in Quiz.objects.filter(workshop__slug__startswith="demo-"):
            if quiz.status in ("upcoming", "draft"):
                self.assertEqual(quiz.attempts.count(), 0, quiz)

        # Mobile: two quizzes on day 3, a 12-question quiz, a 3-point question, long texts.
        mobile = self.demo_quizzes("demo-mobile")
        self.assertEqual(mobile.count(), 9)
        self.assertEqual(mobile.filter(day=3).count(), 2)
        self.assertEqual(set(mobile.values_list("day", flat=True)), set(range(1, 9)))
        self.assertTrue(mobile.annotate(n=Count("questions")).filter(n=12).exists())
        self.assertTrue(Question.objects.filter(quiz__in=mobile, points=3).exists())
        self.assertTrue(any(len(q.title) > 100 for q in mobile))
        self.assertGreater(len(Workshop.objects.get(slug="demo-mobile").name), 70)
        names = list(
            User.objects.filter(attempts__quiz__in=mobile).distinct().values_list("first_name", flat=True)
        )
        self.assertGreaterEqual(len(names), 28)
        self.assertIn("", names)  # falls back to the email prefix
        self.assertTrue(any(" " not in n and len(n) >= 40 for n in names))
        self.assertTrue(any("ऀ" <= ch <= "ॿ" for n in names for ch in n))
        self.assertTrue(all(len(n) <= 80 for n in names))  # what the signup form allows

    def test_ties_in_the_small_class(self):
        quiz = self.demo_quizzes("demo-computer-fundamentals").get()
        rows = list(quiz.attempts.order_by("-score", "duration_ms", "submitted_at"))
        self.assertEqual(len(rows), 6)
        self.assertEqual([a.score for a in rows], [5, 4, 4, 4, 3, 3])
        fours = [a.duration_ms for a in rows[1:4]]
        self.assertEqual(len(set(fours)), 3)  # time decides
        self.assertEqual(rows[4].duration_ms, rows[5].duration_ms)  # score and time tie
        self.assertLess(rows[4].submitted_at, rows[5].submitted_at)  # earlier submit decides

    def test_every_question_has_exactly_one_correct_choice(self):
        questions = Question.objects.filter(quiz__workshop__slug__startswith="demo-").annotate(
            n=Count("choices"), n_correct=Count("choices", filter=Q(choices__is_correct=True))
        )
        self.assertGreater(questions.count(), 100)
        for question in questions:
            self.assertEqual(question.n, 4, question.text)
            self.assertEqual(question.n_correct, 1, question.text)
            self.assertTrue(question.explanation.strip(), question.text)
            texts = [c.text for c in question.choices.all()]
            self.assertEqual(len(set(texts)), len(texts), question.text)
        for quiz in Quiz.objects.filter(workshop__slug__startswith="demo-"):
            self.assertGreaterEqual(quiz.questions.count(), 3, quiz)

    def test_correct_choice_position_varies(self):
        positions = set()
        for question in Question.objects.filter(quiz__workshop__slug__startswith="demo-"):
            flags = list(question.choices.values_list("is_correct", flat=True))
            positions.add(flags.index(True))
        self.assertEqual(positions, {0, 1, 2, 3})

    def test_scores_match_a_fresh_grade(self):
        attempts = Attempt.objects.filter(
            quiz__workshop__slug__startswith="demo-", submitted_at__isnull=False
        ).select_related("quiz")
        self.assertGreater(attempts.count(), 400)
        scores = set()
        for attempt in attempts:
            stored = (attempt.score, attempt.max_score)
            attempt.grade()
            self.assertEqual(stored, (attempt.score, attempt.max_score), attempt)
            scores.add(attempt.score)
        self.assertGreaterEqual(len(scores), 5)  # a spread, not everyone on full marks

    def test_answers_belong_to_the_attempts_quiz(self):
        answers = Answer.objects.filter(attempt__quiz__workshop__slug__startswith="demo-").select_related(
            "attempt", "question", "choice"
        )
        for answer in answers:
            self.assertEqual(answer.question.quiz_id, answer.attempt.quiz_id)
            self.assertEqual(answer.choice.question_id, answer.question_id)
        # Some questions were left unanswered in submitted attempts.
        partial = (
            Attempt.objects.filter(quiz__workshop__slug="demo-web-dev", submitted_at__isnull=False)
            .annotate(n=Count("answers"))
            .filter(n__lt=5)
        )
        self.assertTrue(partial.exists())

    def test_no_attempt_breaks_the_time_rules(self):
        now = timezone.now()
        attempts = Attempt.objects.filter(quiz__workshop__slug__startswith="demo-").select_related(
            "quiz", "user"
        )
        for attempt in attempts:
            quiz = attempt.quiz
            self.assertFalse(attempt.user.is_staff)
            self.assertGreaterEqual(attempt.started_at, quiz.opens_at, attempt)
            self.assertLess(attempt.started_at, quiz.closes_at, attempt)
            self.assertLessEqual(attempt.started_at, now, attempt)
            if attempt.submitted_at is None:
                self.assertEqual((attempt.duration_ms, attempt.score), (0, 0))
                # Still has plenty of time on the clock.
                self.assertGreater(attempt.deadline, now + timedelta(minutes=30), attempt)
            else:
                self.assertLessEqual(attempt.submitted_at, attempt.deadline, attempt)
                self.assertLessEqual(attempt.submitted_at, now, attempt)
                self.assertLessEqual(attempt.duration_ms, quiz.time_limit_minutes * 60_000, attempt)
                self.assertEqual(
                    attempt.submitted_at - attempt.started_at,
                    timedelta(milliseconds=attempt.duration_ms),
                    attempt,
                )
        durations = list(
            Attempt.objects.filter(quiz__workshop__slug="demo-web-dev").values_list("duration_ms", flat=True)
        )
        self.assertLess(min(durations), 25_000)  # somebody rushed
        self.assertGreaterEqual(max(durations), 5 * 60_000)  # somebody ran out of time

    def test_nothing_is_finalized_by_loading_pages(self):
        """In-progress demo attempts stay in progress when leaderboards are viewed."""
        live = self.demo_quizzes("demo-data-ai").get(day=3)
        self.client.get(reverse("quiz_leaderboard", args=[live.pk]))
        self.client.get(reverse("workshop_leaderboard", args=["demo-data-ai"]))
        self.assertEqual(live.attempts.filter(submitted_at__isnull=True).count(), 8)

    # ---- the loginable student ----

    def test_demo_student_can_log_in_and_has_results(self):
        self.assertIn(f"{LOGIN_EMAIL} / {LOGIN_PASSWORD}", self.output)
        self.assertTrue(self.client.login(username=LOGIN_EMAIL, password=LOGIN_PASSWORD))
        user = User.objects.get(username=LOGIN_EMAIL)
        self.assertFalse(user.is_staff)
        for slug in ("demo-web-dev", "demo-data-ai", "demo-mobile", "demo-computer-fundamentals"):
            self.assertTrue(
                Attempt.objects.filter(user=user, quiz__workshop__slug=slug, submitted_at__isnull=False).exists(),
                slug,
            )
        # Free to take the live quiz.
        live = self.demo_quizzes("demo-data-ai").get(day=3)
        self.assertFalse(Attempt.objects.filter(user=user, quiz=live).exists())
        # Their own result and the answer key render.
        closed = self.demo_quizzes("demo-web-dev").get(day=1)
        response = self.client.get(reverse("quiz_review", args=[closed.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(response.context["attempt"])
        self.assertEqual(len(response.context["questions"]), 5)

    def test_other_demo_students_cannot_log_in(self):
        self.assertFalse(User.objects.get(username="demo-1@example.com").has_usable_password())
        self.assertFalse(self.client.login(username="demo-1@example.com", password=""))

    # ---- pages ----

    def test_pages_render(self):
        web_quiz = self.demo_quizzes("demo-web-dev").get(day=1)
        live = self.demo_quizzes("demo-data-ai").get(day=3)
        urls = [
            reverse("home"),
            reverse("overall_leaderboard"),
            reverse("quiz_detail", args=[live.pk]),
            reverse("quiz_leaderboard", args=[live.pk]),
            reverse("quiz_detail", args=[web_quiz.pk]),
            reverse("quiz_leaderboard", args=[web_quiz.pk]),
            reverse("quiz_review", args=[web_quiz.pk]),
        ]
        for slug in ("demo-web-dev", "demo-data-ai", "demo-cloud-devops", "demo-mobile",
                     "demo-computer-fundamentals"):
            urls += [reverse("workshop_detail", args=[slug]), reverse("workshop_leaderboard", args=[slug])]
        for url in urls:
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200, url)
            self.assertNotContains(response, "@example.com")  # no emails on public pages

    def test_answer_key_hidden_on_the_live_quiz(self):
        live = self.demo_quizzes("demo-data-ai").get(day=3)
        explanation = live.questions.first().explanation
        for name in ("quiz_detail", "quiz_leaderboard"):
            self.assertNotContains(self.client.get(reverse(name, args=[live.pk])), explanation)
        # Logged out, with no attempt: the review page sends you back to the quiz.
        self.assertRedirects(
            self.client.get(reverse("quiz_review", args=[live.pk])), reverse("quiz_detail", args=[live.pk])
        )

    def test_archived_workshop_and_draft_quiz_are_hidden(self):
        archived_quiz = self.demo_quizzes("demo-archived").get()
        draft = self.demo_quizzes("demo-cloud-devops").get(is_published=False)
        hidden = [
            reverse("workshop_detail", args=["demo-archived"]),
            reverse("workshop_leaderboard", args=["demo-archived"]),
            reverse("quiz_detail", args=[archived_quiz.pk]),
            reverse("quiz_review", args=[archived_quiz.pk]),
            reverse("quiz_detail", args=[draft.pk]),
        ]
        for url in hidden:
            self.assertEqual(self.client.get(url).status_code, 404, url)
        self.client.login(username=LOGIN_EMAIL, password=LOGIN_PASSWORD)
        for url in hidden:
            self.assertEqual(self.client.get(url).status_code, 404, url)
        home = self.client.get(reverse("workshop_detail", args=["demo-cloud-devops"]))
        self.assertNotContains(home, "Internet Basics")
        self.assertNotContains(home, draft.title)

    # ---- running it again, and removing it ----

    def test_running_twice_changes_nothing(self):
        before = snapshot()
        counts = (Workshop.objects.count(), Quiz.objects.count(), User.objects.count(), Attempt.objects.count())
        output = seed()
        self.assertIn("already exists", output)
        self.assertEqual(
            counts,
            (Workshop.objects.count(), Quiz.objects.count(), User.objects.count(), Attempt.objects.count()),
        )
        self.assertEqual(before, snapshot())

    def test_reset_rebuilds_the_same_data(self):
        before = snapshot()
        seed("--reset")
        self.assertEqual(before, snapshot())
        self.assertEqual(Workshop.objects.filter(slug__startswith="demo-").count(), 6)
        self.assert_real_data_intact()

    def assert_real_data_intact(self):
        self.assertTrue(Workshop.objects.filter(pk=self.real_workshop.pk, slug="genai-workshop").exists())
        self.assertTrue(Quiz.objects.filter(pk=self.real_quiz.pk).exists())
        self.assertEqual(self.real_quiz.questions.count(), 1)
        self.assertEqual(Choice.objects.filter(question__quiz=self.real_quiz).count(), 2)
        for user in (self.real_user, self.lookalike, self.staff):
            self.assertTrue(User.objects.filter(pk=user.pk).exists(), user)
        attempt = Attempt.objects.get(pk=self.real_attempt.pk)
        self.assertEqual((attempt.score, attempt.duration_ms), (1, 30_000))
        self.assertEqual(attempt.answers.count(), 1)

    def test_clear_removes_only_demo_data(self):
        # The loginable demo student also took a real quiz: that attempt goes with them.
        demo_student = User.objects.get(username=LOGIN_EMAIL)
        Attempt.objects.create(
            user=demo_student, quiz=self.real_quiz, started_at=self.real_quiz.opens_at,
            submitted_at=self.real_quiz.opens_at + timedelta(seconds=40), duration_ms=40_000,
        )
        output = seed("--clear")
        self.assertIn("Removed demo data", output)
        self.assertFalse(Workshop.objects.filter(slug__startswith="demo-").exists())
        self.assertFalse(User.objects.filter(username__startswith="demo-", username__regex=r"^demo-(\d+|student)@").exists())
        self.assertEqual(list(Workshop.objects.values_list("slug", flat=True)), ["genai-workshop"])
        self.assertEqual(Quiz.objects.count(), 1)
        self.assertEqual(Question.objects.count(), 1)
        self.assertEqual(Attempt.objects.count(), 1)
        self.assertEqual(Answer.objects.count(), 1)
        self.assertEqual(User.objects.count(), 3)
        self.assert_real_data_intact()
        # Clearing again is harmless.
        self.assertIn("No demo data", seed("--clear"))
        self.assert_real_data_intact()

    def test_staff_account_with_a_demo_email_is_never_touched(self):
        seed("--clear")
        boss = User.objects.create_user(
            username="demo-7@example.com", email="demo-7@example.com", password="x",
            first_name="Organiser", is_staff=True,
        )
        self.assertFalse(demo_users().filter(pk=boss.pk).exists())
        with self.assertRaises(CommandError):
            seed()
        # Nothing half-created, and the staff account is as it was.
        self.assertFalse(Workshop.objects.filter(slug__startswith="demo-").exists())
        self.assertEqual(demo_users().count(), 0)
        seed("--clear")
        boss.refresh_from_db()
        self.assertEqual((boss.first_name, boss.is_staff), ("Organiser", True))
        self.assert_real_data_intact()

    def test_staff_have_no_demo_attempts(self):
        self.assertFalse(Attempt.objects.filter(user__is_staff=True).exists())
