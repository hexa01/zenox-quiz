"""Question sets: `Quiz.shuffle`, `Quiz.questions_per_student` and `Attempt.question_ids`.

What is promised to the organiser, and the fairness rules of AGENTS.md with sets on:
a student's set is drawn once at Start, they are scored only over that set, nobody
learns the key while the quiz is live, and attempts keep the set they were given.
"""
import json
import random
import re
import unittest
from unittest import mock

from django.core.exceptions import ValidationError
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.urls import reverse

from .. import staff_views
from ..admin import duplicate_workshop
from ..exports import quiz_results_rows
from ..models import Answer, Attempt, Choice, Question, Quiz, Workshop
from ..views import ranked_attempts
from .base import GRACE, KEY_MARKS, SECRET, Base, User, at, minutes, seconds
from .test_agent_api import AgentBase

RADIO = re.compile(r'<input type="radio" name="q_(\d+)" value="(\d+)"')


class SetBase(Base):
    def setUp(self):
        super().setUp()
        self.student = self.make_user("a@example.com", "Asha")

    # ---- builders ----
    def pool(self, n=10, each=3, shuffle=False, state="live", n_wrong=3, **kw):
        quiz = self.make_quiz(
            state, n_questions=0, shuffle=shuffle, questions_per_student=each, **kw
        )
        for i in range(n):
            self.add_question(quiz, order=i + 1, n_wrong=n_wrong, text=f"Pool question {i + 1:02d}?")
        return quiz

    def ids(self, quiz):
        return list(quiz.questions.values_list("id", flat=True))

    def students(self, n):
        return [self.make_user(f"s{i}@example.com", f"Student {i}") for i in range(n)]

    # ---- the flow, through the views ----
    def start(self, quiz, user=None):
        """Press Start as `user` and return their attempt."""
        user = user or self.student
        self.login(user)
        response = self.client.post(self.url("quiz_start", quiz))
        self.assertRedirects(response, self.url("quiz_take", quiz), fetch_redirect_response=False)
        return Attempt.objects.get(user=user, quiz=quiz)

    def take(self, quiz):
        response = self.client.get(self.url("quiz_take", quiz))
        self.assertEqual(response.status_code, 200)
        return response

    def review(self, quiz):
        return self.client.get(self.url("quiz_review", quiz))

    def shown(self, response):
        """Question ids of a take or review page, in the order the page has them."""
        return [item["q"].pk for item in response.context["questions"]]

    def shown_choices(self, response):
        """{question id: [choice ids in page order]} of a take or review page."""
        out = {}
        for item in response.context["questions"]:
            out[item["q"].pk] = [getattr(c, "pk", None) or c["c"].pk for c in item["choices"]]
        return out

    def html_order(self, response):
        """The same two things, read from the HTML of a take page."""
        questions, choices = [], {}
        for question_id, choice_id in RADIO.findall(response.content.decode()):
            question_id, choice_id = int(question_id), int(choice_id)
            if question_id not in choices:
                questions.append(question_id)
            choices.setdefault(question_id, []).append(choice_id)
        return questions, choices

    def outside(self, attempt):
        """Questions of the quiz that are not in this attempt's set."""
        return list(attempt.quiz.questions.exclude(pk__in=attempt.question_ids))

    def inside(self, attempt):
        by_id = {q.pk: q for q in attempt.quiz.questions.all()}
        return [by_id[i] for i in attempt.question_ids]

    def assert_no_key(self, response):
        body = response.content.decode()
        for mark in KEY_MARKS + [SECRET]:
            self.assertNotIn(mark, body)


# --------------------------------------------------------------------------- off


class SettingsOffTests(SetBase):
    """Both settings off, the default: a quiz behaves as it always did."""

    def test_defaults(self):
        quiz = self.make_quiz("live")
        self.assertFalse(quiz.shuffle)
        self.assertIsNone(quiz.questions_per_student)
        self.assertFalse(quiz.has_question_sets)
        self.assertEqual(quiz.draw_question_ids(), [])
        self.assertEqual(quiz.questions_each(7), 7)
        self.assertEqual(Attempt().question_ids, [])

    def test_start_stores_no_set_and_the_page_follows_the_quiz(self):
        quiz = self.make_quiz("live", n_questions=6)
        attempt = self.start(quiz)
        self.assertEqual(attempt.question_ids, [])
        self.assertFalse(attempt.has_own_questions)
        page = self.take(quiz)
        self.assertEqual(self.shown(page), self.ids(quiz))
        for question_id, choice_ids in self.shown_choices(page).items():
            self.assertEqual(choice_ids, sorted(choice_ids))  # as written
        self.assertEqual(self.html_order(page)[0], self.ids(quiz))

    def test_every_question_can_be_answered_and_counts(self):
        quiz = self.make_quiz("live", n_questions=4)
        attempt = self.start(quiz)
        questions = list(quiz.questions.all())
        self.assertEqual(self.save(quiz, questions[0].pk, self.right(questions[0]).pk).status_code, 200)
        self.submit(quiz, [self.right(q) for q in questions[1:3]])
        attempt.refresh_from_db()
        self.assertEqual((attempt.score, attempt.max_score), (3, 4))

    def test_a_question_added_later_reaches_an_attempt_without_a_set(self):
        quiz = self.make_quiz("live", n_questions=2)
        self.start(quiz)
        extra = self.add_question(quiz, order=9)
        self.assertEqual(self.shown(self.take(quiz)), self.ids(quiz))
        self.assertIn(extra.pk, self.shown(self.take(quiz)))

    def test_questions_per_student_must_be_at_least_one(self):
        quiz = self.make_quiz("upcoming")
        quiz.questions_per_student = 0
        with self.assertRaises(ValidationError) as raised:
            quiz.full_clean()
        self.assertIn("questions_per_student", raised.exception.message_dict)
        quiz.questions_per_student = 1
        quiz.full_clean()


# --------------------------------------------------------------------------- the draw


class DrawTests(SetBase):
    def test_subset_has_the_asked_size_no_duplicates_and_only_this_quizs_questions(self):
        other = self.pool(n=10, each=3, title="Other quiz")
        quiz = self.pool(n=30, each=3)
        own_ids = set(self.ids(quiz))
        for user in self.students(15):
            attempt = self.start(quiz, user)
            with self.subTest(user=user.username):
                self.assertEqual(len(attempt.question_ids), 3)
                self.assertEqual(len(set(attempt.question_ids)), 3)
                self.assertLessEqual(set(attempt.question_ids), own_ids)
                self.assertTrue(all(type(i) is int for i in attempt.question_ids))
                self.assertFalse(set(attempt.question_ids) & set(self.ids(other)))

    def test_students_do_not_all_get_the_same_three_of_thirty(self):
        quiz = self.pool(n=30, each=3)
        sets = {frozenset(self.start(quiz, user).question_ids) for user in self.students(12)}
        self.assertGreater(len(sets), 1)

    def test_the_draw_uses_the_system_random_source(self):
        # Deterministic: the "random" source picks the last N and reverses on shuffle.
        class Fake:
            def sample(self, population, k):
                return list(population)[-k:]

            def shuffle(self, items):
                items.reverse()

        quiz = self.pool(n=8, each=3)
        ids = self.ids(quiz)
        with mock.patch("random.SystemRandom", Fake):
            self.assertEqual(quiz.draw_question_ids(), ids[-3:])
            quiz.shuffle = True
            self.assertEqual(quiz.draw_question_ids(), ids[-3:][::-1])
            quiz.questions_per_student = None
            self.assertEqual(quiz.draw_question_ids(), ids[::-1])
            attempt = self.start(quiz)  # the view stores what the draw gave for the saved quiz
        self.assertEqual(attempt.question_ids, ids[-3:])

    def test_subset_without_shuffle_stays_in_the_written_order(self):
        quiz = self.pool(n=20, each=6)
        written = self.ids(quiz)
        for user in self.students(8):
            attempt = self.start(quiz, user)
            self.assertEqual(attempt.question_ids, [i for i in written if i in attempt.question_ids])
            self.assertEqual(self.shown(self.take(quiz)), attempt.question_ids)

    def test_written_order_means_the_order_field_not_the_id(self):
        quiz = self.pool(n=6, each=5)
        first = quiz.questions.first()
        Question.objects.filter(pk=first.pk).update(order=99)  # now last
        attempts = [self.start(quiz, user) for user in self.students(10)]
        with_it = [a for a in attempts if first.pk in a.question_ids]
        self.assertTrue(with_it)
        for attempt in with_it:
            self.assertEqual(attempt.question_ids[-1], first.pk)

    def test_asking_for_as_many_or_more_than_there_are_gives_everyone_all(self):
        for each in (4, 5, 99):
            with self.subTest(each=each):
                quiz = self.pool(n=4, each=each, title=f"each {each}")
                self.assertEqual(quiz.questions_each(4), 4)
                for user in [self.make_user(f"e{each}-{i}@example.com") for i in range(3)]:
                    attempt = self.start(quiz, user)
                    self.assertEqual(attempt.question_ids, self.ids(quiz))  # all, as written
                    self.assertEqual(self.shown(self.take(quiz)), self.ids(quiz))

    def test_one_question_each(self):
        quiz = self.pool(n=5, each=1)
        attempt = self.start(quiz)
        self.assertEqual(len(attempt.question_ids), 1)
        page = self.take(quiz)
        self.assertContains(page, 'data-total="1"')
        self.assertContains(page, "Question 1 of 1")

    def test_shuffle_alone_gives_every_question_in_some_order(self):
        quiz = self.pool(n=12, each=None, shuffle=True)
        orders = set()
        for user in self.students(8):
            attempt = self.start(quiz, user)
            self.assertEqual(sorted(attempt.question_ids), sorted(self.ids(quiz)))
            orders.add(tuple(attempt.question_ids))
        self.assertGreater(len(orders), 1)

    def test_shuffle_with_a_subset(self):
        quiz = self.pool(n=30, each=5, shuffle=True)
        attempts = [self.start(quiz, user) for user in self.students(10)]
        for attempt in attempts:
            self.assertEqual(len(set(attempt.question_ids)), 5)
            self.assertLessEqual(set(attempt.question_ids), set(self.ids(quiz)))
        self.assertGreater(len({frozenset(a.question_ids) for a in attempts}), 1)
        # Not just "the written order": at least one student's five are out of it.
        self.assertTrue(any(a.question_ids != sorted(a.question_ids) for a in attempts))

    def test_nothing_is_drawn_when_the_quiz_cannot_be_started(self):
        self.login(self.student)
        for quiz in (self.pool(state="upcoming"), self.pool(state="closed"), self.pool(n=0)):
            self.client.post(self.url("quiz_start", quiz))
        self.assertFalse(Attempt.objects.exists())


# --------------------------------------------------------------------------- fixed at Start


class FixedAtStartTests(SetBase):
    def setUp(self):
        super().setUp()
        self.quiz = self.pool(n=30, each=4, shuffle=True)

    def test_refresh_shows_the_same_set_in_the_same_order(self):
        attempt = self.start(self.quiz)
        first = self.take(self.quiz)
        for _ in range(4):
            again = self.take(self.quiz)
            self.assertEqual(self.shown(again), attempt.question_ids)
            self.assertEqual(self.shown_choices(again), self.shown_choices(first))
            self.assertEqual(self.html_order(again), self.html_order(first))
        self.assertEqual(self.html_order(first)[0], attempt.question_ids)

    def test_a_second_start_never_draws_again(self):
        attempt = self.start(self.quiz)
        before = list(attempt.question_ids)
        for _ in range(5):  # double click, back button, coming back later
            self.assertEqual(self.start(self.quiz).question_ids, before)
        self.assertEqual(Attempt.objects.filter(user=self.student, quiz=self.quiz).count(), 1)

    def test_a_second_start_does_not_even_ask_for_a_new_draw_to_be_stored(self):
        attempt = self.start(self.quiz)
        before = list(attempt.question_ids)
        with mock.patch.object(Quiz, "draw_question_ids", return_value=self.ids(self.quiz)[:4]):
            self.client.post(self.url("quiz_start", self.quiz))
        attempt.refresh_from_db()
        self.assertEqual(attempt.question_ids, before)

    def test_start_after_submitting_keeps_the_set_and_the_result(self):
        attempt = self.start(self.quiz)
        self.submit(self.quiz, [self.right(self.inside(attempt)[0])])
        attempt.refresh_from_db()
        before = (list(attempt.question_ids), attempt.score, attempt.max_score, attempt.submitted_at)
        self.client.post(self.url("quiz_start", self.quiz))
        attempt.refresh_from_db()
        self.assertEqual(
            (attempt.question_ids, attempt.score, attempt.max_score, attempt.submitted_at), before
        )

    def test_logging_out_and_back_in_shows_the_same_set(self):
        attempt = self.start(self.quiz)
        first = self.html_order(self.take(self.quiz))
        self.client.logout()
        self.login(self.student)
        self.assertEqual(self.html_order(self.take(self.quiz)), first)
        self.assertEqual(first[0], attempt.question_ids)

    def test_get_requests_never_create_or_change_a_set(self):
        self.login(self.student)
        for name in ("quiz_start", "quiz_take", "quiz_submit", "quiz_review", "quiz_detail"):
            self.client.get(self.url(name, self.quiz))
        self.assertFalse(Attempt.objects.exists())

    def test_each_student_sees_their_own_set_not_someone_elses(self):
        other = self.make_user("b@example.com", "Bina")
        mine = self.start(self.quiz)
        theirs = self.start(self.quiz, other)
        self.assertEqual(self.shown(self.take(self.quiz)), theirs.question_ids)  # logged in as Bina
        self.login(self.student)
        page = self.take(self.quiz)
        self.assertEqual(self.shown(page), mine.question_ids)
        body = page.content.decode()
        for question in self.outside(mine):
            self.assertNotIn(question.text, body)
            self.assertNotIn(f'name="q_{question.pk}"', body)


# --------------------------------------------------------------------------- choice order


class ChoiceOrderTests(SetBase):
    def test_choice_order_is_stable_and_not_the_same_for_everyone(self):
        quiz = self.pool(n=6, each=None, shuffle=True, n_wrong=4)
        seen = {}
        for user in self.students(6):
            self.start(quiz, user)
            first = self.take(quiz)
            for _ in range(3):
                self.assertEqual(self.shown_choices(self.take(quiz)), self.shown_choices(first))
            self.assertEqual(self.html_order(first)[1], self.shown_choices(first))
            seen[user.pk] = self.shown_choices(first)
        for orders in seen.values():
            for question_id, choice_ids in orders.items():
                # Same choices, nothing lost or doubled.
                self.assertEqual(
                    sorted(choice_ids),
                    list(Choice.objects.filter(question_id=question_id).values_list("id", flat=True)),
                )
        flat = [tuple(ids) for orders in seen.values() for ids in orders.values()]
        self.assertTrue(any(list(ids) != sorted(ids) for ids in flat))  # some are moved
        per_student = {tuple(tuple(orders[q]) for q in sorted(orders)) for orders in seen.values()}
        self.assertGreater(len(per_student), 1)  # and not the same way for everyone

    def test_review_keeps_the_order_the_student_had(self):
        quiz = self.pool(n=8, each=5, shuffle=True, n_wrong=4)
        attempt = self.start(quiz)
        taken = self.take(quiz)
        self.submit(quiz, [self.right(q) for q in self.inside(attempt)[:2]])
        Quiz.objects.filter(pk=quiz.pk).update(opens_at=self.now - minutes(200))
        review = self.review(quiz)
        self.assertEqual(review.status_code, 200)
        self.assertEqual(self.shown(review), attempt.question_ids)
        self.assertEqual(self.shown_choices(review), self.shown_choices(taken))

    def test_choices_are_not_shuffled_without_the_setting(self):
        quiz = self.pool(n=8, each=4, shuffle=False, n_wrong=4)
        for user in self.students(4):
            self.start(quiz, user)
            for choice_ids in self.shown_choices(self.take(quiz)).values():
                self.assertEqual(choice_ids, sorted(choice_ids))

    def test_a_choice_added_or_removed_later_still_has_a_place(self):
        quiz = self.pool(n=3, each=None, shuffle=True, n_wrong=3)
        attempt = self.start(quiz)
        question = self.inside(attempt)[0]
        added = Choice.objects.create(question=question, text="added later", is_correct=False)
        self.wrong(question).delete()
        choice_ids = self.shown_choices(self.take(quiz))[question.pk]
        self.assertIn(added.pk, choice_ids)
        self.assertEqual(sorted(choice_ids), list(question.choices.values_list("id", flat=True)))
        self.assertEqual(self.shown_choices(self.take(quiz))[question.pk], choice_ids)

    def test_the_saved_pick_is_marked_whatever_the_order(self):
        quiz = self.pool(n=5, each=3, shuffle=True, n_wrong=4)
        attempt = self.start(quiz)
        question = self.inside(attempt)[1]
        pick = self.wrong(question)
        self.assertEqual(self.save(quiz, question.pk, pick.pk).status_code, 200)
        page = self.take(quiz)
        item = page.context["questions"][1]
        self.assertEqual(item["picked"], pick.pk)
        self.assertEqual(page.context["n_answered"], 1)
        self.assertContains(page, f'name="q_{question.pk}" value="{pick.pk}" checked')

    # The two below describe a gap, see the report: the choice order is worked out
    # from `quiz.shuffle` as it is *now*, so flipping the setting while a student is
    # answering rearranges the choices under them on the next reload.
    def test_turning_shuffle_off_does_not_rearrange_a_running_attempt(self):
        quiz = self.pool(n=6, each=None, shuffle=True, n_wrong=4)
        users = self.students(4)
        before = {}
        for user in users:
            self.start(quiz, user)
            before[user.pk] = self.shown_choices(self.take(quiz))
        Quiz.objects.filter(pk=quiz.pk).update(shuffle=False)
        for user in users:
            self.login(user)
            self.assertEqual(self.shown_choices(self.take(quiz)), before[user.pk])

    def test_turning_shuffle_on_does_not_rearrange_a_running_attempt(self):
        quiz = self.pool(n=10, each=6, shuffle=False, n_wrong=4)
        users = self.students(4)
        before = {}
        for user in users:
            self.start(quiz, user)
            before[user.pk] = self.shown_choices(self.take(quiz))
        Quiz.objects.filter(pk=quiz.pk).update(shuffle=True)
        for user in users:
            self.login(user)
            self.assertEqual(self.shown_choices(self.take(quiz)), before[user.pk])


# --------------------------------------------------------------------------- the take page


class TakePageTests(SetBase):
    def test_totals_match_the_set_size(self):
        quiz = self.pool(n=30, each=7, shuffle=True)
        attempt = self.start(quiz)
        page = self.take(quiz)
        body = page.content.decode()
        self.assertEqual(len(page.context["questions"]), 7)
        self.assertIn('data-total="7"', body)
        self.assertEqual(body.count('<fieldset class="question'), 7)
        for number in range(1, 8):
            self.assertIn(f"Question {number} of 7", body)
        self.assertNotIn("Question 8 of", body)
        self.assertNotIn("of 30", body)
        self.assertRegex(body, r'of <span class="num">7</span> answered')
        self.assertEqual(self.html_order(page)[0], attempt.question_ids)

    def test_answered_count_is_over_the_set(self):
        quiz = self.pool(n=12, each=4)
        attempt = self.start(quiz)
        for question in self.inside(attempt)[:3]:
            self.save(quiz, question.pk, self.wrong(question).pk)
        self.assertEqual(self.take(quiz).context["n_answered"], 3)

    def test_the_take_page_hides_the_key(self):
        quiz = self.pool(n=12, each=4, shuffle=True)
        self.start(quiz)
        self.assert_no_key(self.take(quiz))


# --------------------------------------------------------------------------- outside the set


class OutsideTheSetTests(SetBase):
    def setUp(self):
        super().setUp()
        self.quiz = self.pool(n=10, each=3)
        self.attempt_ = self.start(self.quiz)
        self.mine = self.inside(self.attempt_)
        self.foreign = self.outside(self.attempt_)

    def test_autosave_of_a_foreign_question_is_refused(self):
        for question in self.foreign:
            for choice in (self.right(question), self.wrong(question)):
                response = self.save(self.quiz, question.pk, choice.pk)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json(), {"ok": False})
        # ids sent as strings, the way the page sends them
        response = self.save(self.quiz, str(self.foreign[0].pk), str(self.right(self.foreign[0]).pk))
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Answer.objects.exists())

    def test_autosave_refusal_says_the_same_for_a_right_and_a_wrong_choice(self):
        # Otherwise the refusal itself would leak the key of questions outside the set.
        question = self.foreign[0]
        right = self.save(self.quiz, question.pk, self.right(question).pk)
        wrong = self.save(self.quiz, question.pk, self.wrong(question).pk)
        self.assertEqual((right.status_code, right.content), (wrong.status_code, wrong.content))

    def test_autosave_inside_the_set_works_and_says_nothing_about_the_key(self):
        for question in self.mine:
            for choice in (self.wrong(question), self.right(question)):
                response = self.save(self.quiz, question.pk, choice.pk)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {"ok": True})
        self.assertEqual(Answer.objects.filter(attempt=self.attempt_).count(), 3)

    def test_own_question_with_a_foreign_questions_choice_is_refused(self):
        response = self.save(self.quiz, self.mine[0].pk, self.right(self.foreign[0]).pk)
        self.assertEqual(response.status_code, 400)
        self.submit(self.quiz, **{f"q_{self.mine[0].pk}": self.right(self.foreign[0]).pk})
        self.attempt_.refresh_from_db()
        self.assertEqual(self.attempt_.score, 0)
        self.assertFalse(Answer.objects.exists())

    def test_crafted_submit_stores_and_scores_nothing_outside_the_set(self):
        everything = [self.right(q) for q in self.quiz.questions.all()]
        self.assertRedirects(
            self.submit(self.quiz, everything), self.url("quiz_review", self.quiz),
            fetch_redirect_response=False,
        )
        self.attempt_.refresh_from_db()
        self.assertEqual((self.attempt_.score, self.attempt_.max_score), (3, 3))
        self.assertEqual(
            set(Answer.objects.filter(attempt=self.attempt_).values_list("question_id", flat=True)),
            set(self.attempt_.question_ids),
        )

    def test_only_foreign_answers_scores_zero_of_three(self):
        self.submit(self.quiz, [self.right(q) for q in self.foreign])
        self.attempt_.refresh_from_db()
        self.assertEqual((self.attempt_.score, self.attempt_.max_score), (0, 3))
        self.assertFalse(Answer.objects.exists())

    def test_an_answer_row_outside_the_set_is_never_counted(self):
        # Belt and braces: even a row put there some other way scores nothing.
        for question in self.foreign:
            Answer.objects.create(attempt=self.attempt_, question=question, choice=self.right(question))
        self.submit(self.quiz, [self.right(self.mine[0])])
        self.attempt_.refresh_from_db()
        self.assertEqual((self.attempt_.score, self.attempt_.max_score), (1, 3))

    def test_score_is_counted_over_the_own_set(self):
        self.save(self.quiz, self.mine[0].pk, self.right(self.mine[0]).pk)
        self.submit(self.quiz, [self.wrong(self.mine[1])])
        self.attempt_.refresh_from_db()
        self.assertEqual((self.attempt_.score, self.attempt_.max_score), (1, 3))
        page = self.review(self.quiz)
        self.assertContains(page, '<dd class="score-big">1<small>/3</small></dd>', html=True)

    def test_score_never_exceeds_the_maximum_for_any_student(self):
        quiz = self.pool(n=12, each=4, shuffle=True, title="Many")
        everything = [self.right(q) for q in quiz.questions.all()]
        for user in self.students(8):
            self.start(quiz, user)
            self.submit(quiz, everything)
        for attempt in Attempt.objects.filter(quiz=quiz):
            self.assertEqual((attempt.score, attempt.max_score), (4, 4))

    def test_points_are_summed_over_the_own_set(self):
        quiz = self.make_quiz("live", n_questions=0, questions_per_student=2, title="Points")
        for order, points in enumerate([1, 2, 5, 10], start=1):
            self.add_question(quiz, points=points, order=order)
        by_id = {q.pk: q for q in quiz.questions.all()}
        for user in self.students(6):
            attempt = self.start(quiz, user)
            mine = [by_id[i] for i in attempt.question_ids]
            self.submit(quiz, [self.right(q) for q in quiz.questions.all()])
            attempt.refresh_from_db()
            self.assertEqual(attempt.max_score, sum(q.points for q in mine))
            self.assertEqual(attempt.score, attempt.max_score)

    def test_another_students_set_cannot_be_written_to(self):
        other = self.make_user("b@example.com", "Bina")
        theirs = self.start(self.quiz, other)
        only_mine = [q for q in self.mine if q.pk not in theirs.question_ids]
        if not only_mine:
            self.skipTest("the two sets happened to be the same")
        # Logged in as Bina: a question of Asha's set is foreign to her.
        self.assertEqual(self.save(self.quiz, only_mine[0].pk, self.right(only_mine[0]).pk).status_code, 400)
        self.assertFalse(Answer.objects.exists())


# --------------------------------------------------------------------------- the deadline


class DeadlineTests(SetBase):
    def setUp(self):
        super().setUp()
        self.quiz = self.pool(n=10, each=3, shuffle=True, time_limit_minutes=10, open_minutes=60)

    def started(self):
        attempt = self.start(self.quiz)
        mine = self.inside(attempt)
        self.save(self.quiz, mine[0].pk, self.right(mine[0]).pk)
        self.save(self.quiz, mine[1].pk, self.wrong(mine[1]).pk)
        return attempt, mine

    def test_abandoned_attempt_is_graded_over_its_set(self):
        attempt, _ = self.started()
        self.client.logout()
        with at(attempt.deadline + seconds(GRACE + 1)):
            self.client.get(self.url("quiz_leaderboard", self.quiz))  # somebody else looks
        attempt.refresh_from_db()
        self.assertEqual(attempt.submitted_at, attempt.deadline)
        self.assertEqual((attempt.score, attempt.max_score), (1, 3))
        self.assertEqual(attempt.duration_ms, 10 * 60 * 1000)

    def test_coming_back_after_the_deadline_locks_it_over_the_set(self):
        attempt, _ = self.started()
        with at(attempt.deadline + seconds(1)):
            self.assertRedirects(
                self.client.get(self.url("quiz_take", self.quiz)),
                self.url("quiz_review", self.quiz), fetch_redirect_response=False,
            )
        attempt.refresh_from_db()
        self.assertEqual((attempt.score, attempt.max_score), (1, 3))

    def test_a_late_submit_adds_nothing_and_is_graded_over_the_set(self):
        attempt, mine = self.started()
        everything = [self.right(q) for q in self.quiz.questions.all()]
        with at(attempt.deadline + seconds(GRACE + 5)):
            self.submit(self.quiz, everything)
        attempt.refresh_from_db()
        self.assertEqual((attempt.score, attempt.max_score), (1, 3))
        self.assertEqual(attempt.submitted_at, attempt.deadline)

    def test_a_submit_inside_the_grace_still_cannot_reach_outside_the_set(self):
        attempt, mine = self.started()
        everything = [self.right(q) for q in self.quiz.questions.all()]
        with at(attempt.deadline + seconds(GRACE - 1)):
            self.submit(self.quiz, everything)
        attempt.refresh_from_db()
        self.assertEqual((attempt.score, attempt.max_score), (3, 3))
        self.assertEqual(Answer.objects.filter(attempt=attempt).count(), 3)

    def test_autosave_after_the_deadline_is_closed_not_stored(self):
        attempt, mine = self.started()
        with at(attempt.deadline + seconds(1)):
            response = self.save(self.quiz, mine[2].pk, self.right(mine[2]).pk)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(Answer.objects.filter(attempt=attempt).count(), 2)

    def test_finalize_expired_without_grace_grades_over_the_set(self):
        attempt, _ = self.started()
        with at(self.quiz.closes_at + seconds(1)):
            self.client.get(self.url("quiz_review", self.quiz))
        attempt.refresh_from_db()
        self.assertIsNotNone(attempt.submitted_at)
        self.assertEqual((attempt.score, attempt.max_score), (1, 3))


# --------------------------------------------------------------------------- rule 1


class AnswerKeyTests(SetBase):
    def setUp(self):
        super().setUp()
        self.quiz = self.pool(n=10, each=3, shuffle=True)

    def close(self):
        Quiz.objects.filter(pk=self.quiz.pk).update(opens_at=self.now - minutes(200))

    def test_nothing_leaks_while_live(self):
        attempt = self.start(self.quiz)
        mine = self.inside(attempt)
        self.assert_no_key(self.take(self.quiz))
        saved = self.save(self.quiz, mine[0].pk, self.right(mine[0]).pk)
        self.assertEqual(json.loads(saved.content), {"ok": True})
        self.submit(self.quiz, [self.right(mine[1])])
        review = self.review(self.quiz)
        self.assertEqual(review.status_code, 200)
        self.assertFalse(review.context["revealed"])
        self.assertEqual(review.context["questions"], [])
        self.assert_no_key(review)
        for name in ("quiz_detail", "quiz_leaderboard"):
            self.assert_no_key(self.client.get(self.url(name, self.quiz)))
        self.assert_no_key(self.client.get(reverse("workshop_detail", args=[self.workshop.slug])))
        # Nor the texts of the questions and choices this student was not given.
        body = review.content.decode() + self.client.get(self.url("quiz_detail", self.quiz)).content.decode()
        for question in self.quiz.questions.all():
            self.assertNotIn(question.text, body)
            self.assertNotIn(self.right(question).text, body)

    def test_a_visitor_and_a_student_without_an_attempt_see_nothing_while_live(self):
        self.assertRedirects(self.review(self.quiz), self.url("quiz_detail", self.quiz))
        self.login(self.student)
        self.assertRedirects(self.review(self.quiz), self.url("quiz_detail", self.quiz))

    def test_after_the_close_a_student_reviews_their_own_set_with_the_key(self):
        attempt = self.start(self.quiz)
        mine = self.inside(attempt)
        self.submit(self.quiz, [self.right(mine[0]), self.wrong(mine[1])])
        self.close()
        review = self.review(self.quiz)
        self.assertTrue(review.context["revealed"])
        self.assertEqual(self.shown(review), attempt.question_ids)
        items = review.context["questions"]
        self.assertEqual([i["got_it"] for i in items], [True, False, False])
        self.assertEqual([i["answered"] for i in items], [True, True, False])
        body = review.content.decode()
        self.assertIn(SECRET, body)
        self.assertIn("Question 3 of 3", body)
        self.assertNotIn("Question 4 of", body)
        for question in self.outside(attempt):
            self.assertNotIn(question.text, body)

    def test_after_the_close_visitors_and_staff_see_the_whole_quiz(self):
        attempt = self.start(self.quiz)
        self.submit(self.quiz)
        self.close()
        self.client.logout()
        whole = self.ids(self.quiz)
        self.assertEqual(self.shown(self.review(self.quiz)), whole)
        self.login(self.make_user("late@example.com", "No attempt"))
        self.assertEqual(self.shown(self.review(self.quiz)), whole)
        self.login(self.make_staff())
        review = self.review(self.quiz)
        self.assertEqual(self.shown(review), whole)
        for choice_ids in self.shown_choices(review).values():
            self.assertEqual(choice_ids, sorted(choice_ids))  # as written, nobody's shuffle

    def test_closing_finalizes_a_running_attempt_before_showing_the_key(self):
        attempt = self.start(self.quiz)
        mine = self.inside(attempt)
        self.save(self.quiz, mine[0].pk, self.right(mine[0]).pk)
        self.close()
        review = self.review(self.quiz)
        self.assertEqual(review.status_code, 200)
        attempt.refresh_from_db()
        self.assertIsNotNone(attempt.submitted_at)
        self.assertEqual((attempt.score, attempt.max_score), (1, 3))
        # ... and the key they now see cannot be used: nothing more is stored.
        self.assertEqual(self.save(self.quiz, mine[1].pk, self.right(mine[1]).pk).status_code, 409)
        self.submit(self.quiz, [self.right(q) for q in mine])
        attempt.refresh_from_db()
        self.assertEqual(attempt.score, 1)


# --------------------------------------------------------------------------- staff


class StaffPreviewTests(SetBase):
    def test_staff_can_take_a_live_quiz_with_sets_and_see_the_key_for_their_set(self):
        quiz = self.pool(n=10, each=3, shuffle=True)
        staff = self.make_staff()
        attempt = self.start(quiz, staff)
        self.assertEqual(len(attempt.question_ids), 3)
        page = self.take(quiz)
        self.assertEqual(self.shown(page), attempt.question_ids)
        self.assert_no_key(page)
        mine = self.inside(attempt)
        self.assertEqual(self.save(quiz, mine[0].pk, self.right(mine[0]).pk).status_code, 200)
        foreign = self.outside(attempt)[0]
        self.assertEqual(self.save(quiz, foreign.pk, self.right(foreign).pk).status_code, 400)
        self.submit(quiz, [self.right(mine[1])])
        attempt.refresh_from_db()
        self.assertEqual((attempt.score, attempt.max_score), (2, 3))
        review = self.review(quiz)  # still live: staff preview
        self.assertTrue(review.context["revealed"])
        self.assertEqual(self.shown(review), attempt.question_ids)
        self.assertEqual(self.shown_choices(review), self.shown_choices(page))
        self.assertContains(review, "Staff preview")
        self.assertContains(review, SECRET)
        self.assertEqual(ranked_attempts(quiz, fresh=True), [])  # never on the board

    def test_staff_without_an_attempt_preview_the_whole_live_quiz(self):
        quiz = self.pool(n=10, each=3, shuffle=True)
        self.login(self.make_staff())
        review = self.review(quiz)
        self.assertEqual(self.shown(review), self.ids(quiz))

    def test_staff_can_open_the_pages_of_a_draft_with_sets(self):
        quiz = self.pool(n=10, each=3, shuffle=True, state="draft")
        self.login(self.make_staff())
        detail = self.client.get(self.url("quiz_detail", quiz))
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.context["n_questions"], 3)
        self.assertEqual(self.shown(self.review(quiz)), self.ids(quiz))
        self.client.post(self.url("quiz_start", quiz))  # a draft cannot be started
        self.assertFalse(Attempt.objects.exists())


# --------------------------------------------------------------------------- leaderboard


class LeaderboardTests(SetBase):
    def finished(self, quiz, email, n_right, ms):
        user = self.make_user(email, email.split("@")[0])
        attempt = self.start(quiz, user)
        self.submit(quiz, [self.right(q) for q in self.inside(attempt)[:n_right]])
        Attempt.objects.filter(pk=attempt.pk).update(duration_ms=ms)
        return user

    def test_score_then_time_with_shared_ranks(self):
        quiz = self.pool(n=30, each=3, shuffle=True)
        slow = self.finished(quiz, "slow@example.com", 3, 60_000)
        fast = self.finished(quiz, "fast@example.com", 3, 20_000)
        tie1 = self.finished(quiz, "tie1@example.com", 2, 30_010)
        tie2 = self.finished(quiz, "tie2@example.com", 2, 30_040)  # same tenth: shared
        last = self.finished(quiz, "last@example.com", 0, 1_000)
        staff = self.make_staff()
        self.start(quiz, staff)
        self.submit(quiz)
        rows = ranked_attempts(quiz, fresh=True)
        self.assertEqual([r.user_id for r in rows][:2], [fast.pk, slow.pk])
        self.assertEqual({r.user_id for r in rows[2:4]}, {tie1.pk, tie2.pk})
        self.assertEqual([r.rank for r in rows], [1, 2, 3, 3, 5])
        self.assertEqual([r.tied for r in rows], [False, False, True, True, False])
        self.assertEqual(rows[-1].user_id, last.pk)
        self.assertTrue(all(r.max_score == 3 for r in rows))
        self.assertNotIn(staff.pk, [r.user_id for r in rows])
        self.client.logout()
        board = self.client.get(self.url("quiz_leaderboard", quiz))
        self.assertEqual([r.rank for r in board.context["rows"]], [1, 2, 3, 3, 5])
        body = board.content.decode()
        self.assertIn('3<span class="of">/3</span>', body)
        self.assertNotIn("@example.com", body)  # rule 7
        self.assert_no_key(board)


# --------------------------------------------------------------------------- settings changed


class SettingsChangedTests(SetBase):
    def test_attempt_started_before_the_settings_were_turned_on_keeps_the_whole_quiz(self):
        quiz = self.make_quiz("live", n_questions=6)
        early = self.start(quiz)
        Quiz.objects.filter(pk=quiz.pk).update(shuffle=True, questions_per_student=2)
        quiz.refresh_from_db()
        late_user = self.make_user("late@example.com", "Late")
        late = self.start(quiz, late_user)
        self.assertEqual(len(late.question_ids), 2)

        self.login(self.student)
        self.client.post(self.url("quiz_start", quiz))  # pressing Start again draws nothing
        early.refresh_from_db()
        self.assertEqual(early.question_ids, [])
        page = self.take(quiz)
        self.assertEqual(self.shown(page), self.ids(quiz))
        for choice_ids in self.shown_choices(page).values():
            self.assertEqual(choice_ids, sorted(choice_ids))
        self.assertContains(page, 'data-total="6"')
        questions = list(quiz.questions.all())
        self.assertEqual(self.save(quiz, questions[5].pk, self.right(questions[5]).pk).status_code, 200)
        self.submit(quiz, [self.right(q) for q in questions[:4]])
        early.refresh_from_db()
        self.assertEqual((early.score, early.max_score), (5, 6))
        row = [r for r in quiz_results_rows(quiz) if r[2] == self.student.email][0]
        self.assertNotIn("Not in their set", row)

    def test_an_attempt_keeps_its_set_when_the_settings_are_turned_off(self):
        quiz = self.pool(n=10, each=3, shuffle=True)
        attempt = self.start(quiz)
        before = list(attempt.question_ids)
        Quiz.objects.filter(pk=quiz.pk).update(shuffle=False, questions_per_student=None)
        self.assertEqual(self.shown(self.take(quiz)), before)
        self.assertContains(self.take(quiz), 'data-total="3"')
        foreign = self.outside(attempt)[0]
        self.assertEqual(self.save(quiz, foreign.pk, self.right(foreign).pk).status_code, 400)
        self.client.post(self.url("quiz_start", quiz))
        self.submit(quiz, [self.right(q) for q in quiz.questions.all()])
        attempt.refresh_from_db()
        self.assertEqual(attempt.question_ids, before)
        self.assertEqual((attempt.score, attempt.max_score), (3, 3))
        # A student who starts now gets the plain quiz.
        late = self.start(Quiz.objects.get(pk=quiz.pk), self.make_user("late@example.com"))
        self.assertEqual(late.question_ids, [])
        self.assertEqual(self.shown(self.take(quiz)), self.ids(quiz))

    def test_an_attempt_keeps_its_set_when_the_number_changes(self):
        quiz = self.pool(n=10, each=3)
        attempt = self.start(quiz)
        before = list(attempt.question_ids)
        Quiz.objects.filter(pk=quiz.pk).update(questions_per_student=6)
        self.assertEqual(self.shown(self.take(quiz)), before)
        self.submit(quiz, [self.right(q) for q in quiz.questions.all()])
        attempt.refresh_from_db()
        self.assertEqual((attempt.score, attempt.max_score), (3, 3))
        late = self.start(Quiz.objects.get(pk=quiz.pk), self.make_user("late@example.com"))
        self.assertEqual(len(late.question_ids), 6)

    def test_regrade_after_the_settings_change_keeps_each_attempt_as_it_was(self):
        quiz = self.pool(n=10, each=3)
        with_set = self.start(quiz)
        self.submit(quiz, [self.right(q) for q in self.inside(with_set)[:2]])
        Quiz.objects.filter(pk=quiz.pk).update(questions_per_student=None)
        quiz.refresh_from_db()
        plain_user = self.make_user("plain@example.com")
        plain = self.start(quiz, plain_user)
        self.submit(quiz, [self.right(q) for q in quiz.questions.all()[:7]])
        quiz.regrade()
        with_set.refresh_from_db()
        plain.refresh_from_db()
        self.assertEqual((with_set.score, with_set.max_score), (2, 3))
        self.assertEqual((plain.score, plain.max_score), (7, 10))


# --------------------------------------------------------------------------- questions edited


class QuestionsEditedTests(SetBase):
    def setUp(self):
        super().setUp()
        self.quiz = self.pool(n=10, each=4, shuffle=True)

    def test_a_deleted_question_drops_out_of_a_running_attempt(self):
        attempt = self.start(self.quiz)
        mine = self.inside(attempt)
        self.save(self.quiz, mine[0].pk, self.right(mine[0]).pk)
        self.save(self.quiz, mine[1].pk, self.right(mine[1]).pk)
        gone = mine[0].pk
        mine[0].delete()
        page = self.take(self.quiz)
        self.assertEqual(self.shown(page), [i for i in attempt.question_ids if i != gone])
        self.assertContains(page, 'data-total="3"')
        self.assertContains(page, "Question 3 of 3")
        self.assertEqual(page.context["n_answered"], 1)
        self.submit(self.quiz, [])
        attempt.refresh_from_db()
        self.assertEqual((attempt.score, attempt.max_score), (1, 3))
        Quiz.objects.filter(pk=self.quiz.pk).update(opens_at=self.now - minutes(200))
        review = self.review(self.quiz)
        self.assertEqual(self.shown(review), [i for i in attempt.question_ids if i != gone])
        self.assertContains(review, "Question 3 of 3")

    def test_deleting_a_question_regrades_a_submitted_attempt_over_its_set(self):
        attempt = self.start(self.quiz)
        mine = self.inside(attempt)
        self.submit(self.quiz, [self.right(q) for q in mine[:3]])
        attempt.refresh_from_db()
        self.assertEqual((attempt.score, attempt.max_score), (3, 4))
        with self.captureOnCommitCallbacks(execute=True):
            mine[0].delete()  # one they got right
        attempt.refresh_from_db()
        self.assertEqual((attempt.score, attempt.max_score), (2, 3))
        with self.captureOnCommitCallbacks(execute=True):
            self.outside(attempt)[0].delete()  # not theirs: nothing changes
        attempt.refresh_from_db()
        self.assertEqual((attempt.score, attempt.max_score), (2, 3))
        with self.captureOnCommitCallbacks(execute=True):
            mine[3].delete()  # one they left empty
        attempt.refresh_from_db()
        self.assertEqual((attempt.score, attempt.max_score), (2, 2))

    def test_a_question_added_later_is_not_added_to_an_existing_set(self):
        attempt = self.start(self.quiz)
        before = list(attempt.question_ids)
        with self.captureOnCommitCallbacks(execute=True):
            extra = self.add_question(self.quiz, order=50, points=5)
        self.assertEqual(self.shown(self.take(self.quiz)), before)
        self.assertEqual(self.save(self.quiz, extra.pk, self.right(extra).pk).status_code, 400)
        self.submit(self.quiz, [self.right(extra)] + [self.right(q) for q in self.inside(attempt)])
        attempt.refresh_from_db()
        self.assertEqual(attempt.question_ids, before)
        self.assertEqual((attempt.score, attempt.max_score), (4, 4))
        with self.captureOnCommitCallbacks(execute=True):
            self.add_question(self.quiz, order=51)
        attempt.refresh_from_db()
        self.assertEqual((attempt.score, attempt.max_score), (4, 4))

    def test_everyone_gets_all_still_fixes_the_set_at_start(self):
        quiz = self.pool(n=3, each=5, title="Small")
        attempt = self.start(quiz)
        extra = self.add_question(quiz, order=9)
        self.assertNotIn(extra.pk, self.shown(self.take(quiz)))
        self.assertEqual(len(self.shown(self.take(quiz))), 3)
        self.submit(quiz, [self.right(q) for q in quiz.questions.all()])
        attempt.refresh_from_db()
        self.assertEqual((attempt.score, attempt.max_score), (3, 3))

    def test_changing_points_or_the_correct_choice_regrades_over_the_set(self):
        attempt = self.start(self.quiz)
        mine = self.inside(attempt)
        self.submit(self.quiz, [self.right(mine[0]), self.wrong(mine[1])])
        with self.captureOnCommitCallbacks(execute=True):
            mine[0].points = 5
            mine[0].save()
        attempt.refresh_from_db()
        self.assertEqual((attempt.score, attempt.max_score), (5, 8))
        with self.captureOnCommitCallbacks(execute=True):
            foreign = self.outside(attempt)[0]
            foreign.points = 100
            foreign.save()
        attempt.refresh_from_db()
        self.assertEqual((attempt.score, attempt.max_score), (5, 8))
        picked = self.wrong(mine[1])
        with self.captureOnCommitCallbacks(execute=True):
            old = self.right(mine[1])
            old.is_correct = False
            old.save()
            picked.is_correct = True
            picked.save()
        attempt.refresh_from_db()
        self.assertEqual((attempt.score, attempt.max_score), (6, 8))

    def test_every_question_of_a_set_deleted(self):
        attempt = self.start(self.quiz)
        mine = self.inside(attempt)
        foreign = self.outside(attempt)[0]
        for question in mine:
            question.delete()
        page = self.take(self.quiz)
        self.assertEqual(self.shown(page), [])
        self.assertContains(page, 'data-total="0"')
        # The set is not "empty, so the whole quiz": other questions stay closed to them.
        self.assertEqual(self.save(self.quiz, foreign.pk, self.right(foreign).pk).status_code, 400)
        self.submit(self.quiz, [self.right(q) for q in self.quiz.questions.all()])
        attempt.refresh_from_db()
        self.assertEqual((attempt.score, attempt.max_score), (0, 0))
        self.assertEqual(self.review(self.quiz).status_code, 200)

    # A gap, see the report: a question moved to another quiz in the admin (the
    # Question page lets the organiser change its quiz) leaves the maximum but its
    # answer still counts, so the student ends with more points than "out of".
    def test_a_question_moved_to_another_quiz_cannot_leave_score_above_the_maximum(self):
        elsewhere = self.make_quiz("upcoming", title="Elsewhere")
        attempt = self.start(self.quiz)
        mine = self.inside(attempt)
        self.submit(self.quiz, [self.right(q) for q in mine])
        with self.captureOnCommitCallbacks(execute=True):
            mine[0].quiz = elsewhere
            mine[0].save()
        self.quiz.regrade()
        attempt.refresh_from_db()
        self.assertLessEqual(attempt.score, attempt.max_score)


# --------------------------------------------------------------------------- pages


class CountShownTests(SetBase):
    def test_quiz_page_shows_what_one_student_answers(self):
        quiz = self.pool(n=30, each=10)
        for user in (None, self.student):
            if user:
                self.login(user)
            page = self.client.get(self.url("quiz_detail", quiz))
            self.assertEqual(page.context["n_questions"], 10)
            self.assertContains(page, '<dt class="k">Questions</dt><dd class="v">10</dd>', html=True)
            self.assertNotContains(page, '<dd class="v">30</dd>', html=True)

    def test_quiz_page_never_shows_more_than_there_are(self):
        quiz = self.pool(n=4, each=10)
        self.assertEqual(self.client.get(self.url("quiz_detail", quiz)).context["n_questions"], 4)
        plain = self.pool(n=7, each=None, shuffle=True, title="Shuffle only")
        self.assertEqual(self.client.get(self.url("quiz_detail", plain)).context["n_questions"], 7)
        empty = self.pool(n=0, each=5, title="Empty")
        self.assertContains(self.client.get(self.url("quiz_detail", empty)), "Not added yet")

    def test_programme_page_shows_the_count_per_student(self):
        pooled = self.pool(n=30, each=10, state="upcoming", title="Pooled", day=2)
        small = self.pool(n=4, each=10, state="upcoming", title="Small pool", day=2)
        plain = self.make_quiz("upcoming", n_questions=7, title="Plain", day=2)
        page = self.client.get(reverse("workshop_detail", args=[self.workshop.slug]))
        self.assertEqual(page.status_code, 200)
        counts = {
            item["quiz"].pk: item["quiz"].n_questions
            for day in page.context["days"] for item in day["items"]
        }
        self.assertEqual(counts, {pooled.pk: 10, small.pk: 4, plain.pk: 7})
        body = page.content.decode()
        self.assertIn("<b>10</b> questions", body)
        self.assertIn("<b>4</b> questions", body)
        self.assertNotIn("<b>30</b> question", body)
        self.assertNotIn("30 questions", body)

    def test_event_page_and_the_hub_do_not_show_the_pool_size(self):
        event = Workshop.objects.create(name="Stall day", slug="stall-day", kind=Workshop.EVENT)
        self.pool(n=30, each=10, workshop=event, title="Stall quiz")
        page = self.client.get(reverse("event_detail", args=[event.slug]))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "10 questions")
        self.assertNotContains(page, "30 question")
        hub = self.client.get(reverse("home"))
        self.assertEqual(hub.status_code, 200)
        self.assertNotContains(hub, "30 question")


# --------------------------------------------------------------------------- organiser side


class PreflightTests(SetBase):
    def checks(self, quiz):
        return staff_views.quiz_checks(Quiz.objects.select_related("workshop").get(pk=quiz.pk))

    def has(self, quiz, level, fragment):
        return any(lv == level and fragment in text for lv, text in self.checks(quiz))

    def test_no_note_without_the_setting(self):
        self.assertEqual(self.checks(self.make_quiz("upcoming")), [])
        self.assertEqual(self.checks(self.pool(n=5, each=None, shuffle=True, state="upcoming")), [])

    def test_pool_info(self):
        quiz = self.pool(n=30, each=10, state="upcoming")
        self.assertEqual(
            self.checks(quiz),
            [(staff_views.INFO, "Each student gets 10 of the 30 questions, picked at random.")],
        )

    def test_everyone_gets_all_warning(self):
        for n in (4, 10):
            with self.subTest(n=n):
                quiz = self.pool(n=n, each=10, state="upcoming", title=f"n {n}")
                self.assertTrue(self.has(quiz, staff_views.WARNING, "so everyone gets all of them"))
                self.assertTrue(self.has(quiz, staff_views.WARNING, f"the quiz has {n}"))
                self.assertFalse(self.has(quiz, staff_views.INFO, "picked at random"))

    def test_different_points_warning(self):
        quiz = self.pool(n=6, each=3, state="upcoming")
        self.assertFalse(self.has(quiz, staff_views.WARNING, "different points"))
        Question.objects.filter(pk=quiz.questions.first().pk).update(points=3)
        self.assertTrue(self.has(quiz, staff_views.WARNING, "worth different points"))
        self.assertTrue(self.has(quiz, staff_views.INFO, "Each student gets 3 of the 6"))
        # Not when everyone gets every question anyway, or when there are no sets.
        Quiz.objects.filter(pk=quiz.pk).update(questions_per_student=6)
        self.assertFalse(self.has(quiz, staff_views.WARNING, "different points"))
        Quiz.objects.filter(pk=quiz.pk).update(questions_per_student=None)
        self.assertEqual(self.checks(quiz), [])

    def test_no_pool_note_for_a_quiz_without_questions(self):
        quiz = self.pool(n=0, each=5, state="upcoming")
        found = self.checks(quiz)
        self.assertEqual([lv for lv, _ in found], [staff_views.ERROR])

    def test_pool_notes_never_block_the_quiz(self):
        for quiz in (self.pool(n=4, each=10, state="upcoming"), self.pool(n=30, each=10, state="upcoming", title="b")):
            self.assertNotIn(staff_views.ERROR, [lv for lv, _ in self.checks(quiz)])

    def test_admin_page_shows_the_fieldset_and_the_note(self):
        quiz = self.pool(n=30, each=10, state="upcoming")
        self.login(self.make_staff())
        page = self.client.get(reverse("admin:quiz_quiz_change", args=[quiz.pk]))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Questions each student gets")
        self.assertContains(page, 'name="shuffle"')
        self.assertContains(page, 'name="questions_per_student"')
        self.assertContains(page, "Each student gets 10 of the 30 questions, picked at random.")


class ExportTests(SetBase):
    def test_csv_marks_questions_outside_the_set(self):
        quiz = self.pool(n=6, each=2)
        questions = list(quiz.questions.all())
        done = self.start(quiz)
        mine = self.inside(done)
        self.submit(quiz, [self.right(mine[0])] + [self.right(q) for q in self.outside(done)])
        working_user = self.make_user("working@example.com", "Working")
        working = self.start(quiz, working_user)
        self.save(quiz, working.question_ids[0], self.wrong(self.inside(working)[0]).pk)

        rows = quiz_results_rows(quiz)
        header, body = rows[0], rows[1:]
        self.assertEqual(header[10:], [f"Q{i}: {q.text}" for i, q in enumerate(questions, start=1)])
        row = [r for r in body if r[2] == self.student.email][0]
        self.assertEqual(row[4:6], [1, 2])
        expected = []
        for question in questions:
            if question.pk == mine[0].pk:
                expected.append(f"Correct: {self.right(question).text}")
            elif question.pk == mine[1].pk:
                expected.append("Not answered")
            else:
                expected.append("Not in their set")
        self.assertEqual(row[10:], expected)
        self.assertEqual(row[10:].count("Not in their set"), 4)

        row = [r for r in body if r[2] == working_user.email][0]
        self.assertEqual(row[9], "still answering")
        self.assertEqual(row[10:].count("Not in their set"), 4)
        self.assertEqual(row[10:].count("Not answered"), 1)
        self.assertEqual(sum(cell.startswith("Wrong: ") for cell in row[10:]), 1)

    def test_csv_download_through_the_admin(self):
        quiz = self.pool(n=5, each=2)
        self.start(quiz)
        self.submit(quiz)
        self.login(self.make_staff())
        response = self.client.get(reverse("admin:quiz_quiz_export_detail", args=[quiz.pk]))
        self.assertEqual(response["Content-Type"], "text/csv; charset=utf-8")
        text = response.content.decode("utf-8")
        self.assertEqual(text.count("Not in their set"), 3)

    def test_plain_quiz_never_says_not_in_their_set(self):
        quiz = self.make_quiz("live", n_questions=3)
        self.start(quiz)
        self.submit(quiz)
        self.assertEqual(quiz_results_rows(quiz)[1][10:], ["Not answered"] * 3)


class DuplicateTests(SetBase):
    def test_duplicate_workshop_copies_both_settings(self):
        pooled = self.pool(n=6, each=3, shuffle=True, state="upcoming", title="Pooled")
        plain = self.make_quiz("upcoming", title="Plain")
        only_shuffle = self.pool(n=2, each=None, shuffle=True, state="upcoming", title="Shuffled")
        copy = duplicate_workshop(self.workshop)
        got = {q.title: (q.shuffle, q.questions_per_student) for q in copy.quizzes.all()}
        self.assertEqual(
            got, {"Pooled": (True, 3), "Plain": (False, None), "Shuffled": (True, None)}
        )
        new = copy.quizzes.get(title="Pooled")
        self.assertEqual(new.questions.count(), 6)
        self.assertFalse(set(self.ids(new)) & set(self.ids(pooled)))
        self.assertFalse(Attempt.objects.filter(quiz=new).exists())
        self.assertEqual((plain.shuffle, only_shuffle.questions_per_student), (False, None))

    def test_a_set_drawn_on_the_copy_uses_the_copys_questions(self):
        self.pool(n=6, each=3, shuffle=True, title="Pooled")
        copy = duplicate_workshop(self.workshop)
        new = copy.quizzes.get(title="Pooled")
        drawn = new.draw_question_ids()
        self.assertEqual(len(drawn), 3)
        self.assertLessEqual(set(drawn), set(self.ids(new)))


# --------------------------------------------------------------------------- agent API


class AgentApiTests(AgentBase):
    def test_create_with_and_without_the_settings(self):
        data = self.ok(self.new_quiz(), 201)
        self.assertEqual((data["shuffle"], data["questions_per_student"]), (False, None))
        data = self.ok(self.new_quiz(title="Stall", shuffle=True, questions_per_student=10), 201)
        self.assertEqual((data["shuffle"], data["questions_per_student"]), (True, 10))
        quiz = Quiz.objects.get(pk=data["id"])
        self.assertEqual((quiz.shuffle, quiz.questions_per_student), (True, 10))

    def test_set_and_clear_both_fields(self):
        quiz = self.make_quiz("upcoming")
        path = f"quizzes/{quiz.pk}/"
        data = self.ok(self.patch(path, {"shuffle": True, "questions_per_student": 5}))
        self.assertEqual((data["shuffle"], data["questions_per_student"]), (True, 5))
        quiz.refresh_from_db()
        self.assertEqual((quiz.shuffle, quiz.questions_per_student), (True, 5))
        self.assertTrue(quiz.has_question_sets)
        data = self.ok(self.get(path))
        self.assertEqual((data["shuffle"], data["questions_per_student"]), (True, 5))

        data = self.ok(self.patch(path, {"questions_per_student": None}))
        self.assertIsNone(data["questions_per_student"])
        data = self.ok(self.patch(path, {"shuffle": False}))
        self.assertIs(data["shuffle"], False)
        quiz.refresh_from_db()
        self.assertEqual((quiz.shuffle, quiz.questions_per_student), (False, None))
        self.assertFalse(quiz.has_question_sets)
        self.assertEqual(quiz.draw_question_ids(), [])

    def test_zero_and_other_bad_numbers_are_refused(self):
        quiz = self.make_quiz("upcoming", questions_per_student=4)
        path = f"quizzes/{quiz.pk}/"
        for bad in (0, -1, "ten", 2.5, [3]):
            with self.subTest(bad=bad):
                data = self.refused(self.patch(path, {"questions_per_student": bad}))
                self.assertIn("questions_per_student", data["fields"])
                quiz.refresh_from_db()
                self.assertEqual(quiz.questions_per_student, 4)
        data = self.refused(self.new_quiz(title="Zero", questions_per_student=0))
        self.assertIn("questions_per_student", data["fields"])
        self.assertFalse(Quiz.objects.filter(title="Zero").exists())

    def test_json_booleans_turn_shuffle_on_and_off(self):
        quiz = self.make_quiz("upcoming")
        path = f"quizzes/{quiz.pk}/"
        for value in (True, False, True, "false"):
            self.ok(self.patch(path, {"shuffle": value}))
            quiz.refresh_from_db()
            self.assertIs(quiz.shuffle, value is True)

    # A gap in the library's boolean handling, see the report: any string but
    # "false" is taken as true, so "0", "no" and "off" turn shuffle ON with a 200.
    @unittest.expectedFailure
    def test_a_junk_shuffle_value_never_turns_shuffle_on(self):
        quiz = self.make_quiz("upcoming")
        for value in ("0", "no", "off", "sometimes"):
            with self.subTest(value=value):
                response = self.patch(f"quizzes/{quiz.pk}/", {"shuffle": value})
                quiz.refresh_from_db()
                self.assertFalse(quiz.shuffle, f"{value!r} answered {response.status_code}")

    def test_a_students_set_cannot_be_read_or_written_through_the_api(self):
        quiz = self.make_quiz("live", n_questions=6, shuffle=True, questions_per_student=2)
        user = self.make_user()
        attempt = Attempt.objects.create(user=user, quiz=quiz, question_ids=quiz.draw_question_ids())
        before = list(attempt.question_ids)
        self.patch(f"quizzes/{quiz.pk}/", {"question_ids": self.ids_of(quiz)})
        data = self.ok(self.get(f"quizzes/{quiz.pk}/"))
        self.assertNotIn("question_ids", data)
        attempt.refresh_from_db()
        self.assertEqual(attempt.question_ids, before)

    def ids_of(self, quiz):
        return list(quiz.questions.values_list("id", flat=True))

    def test_changing_the_settings_leaves_existing_sets_alone(self):
        quiz = self.make_quiz("live", n_questions=6, shuffle=True, questions_per_student=2)
        user = self.make_user()
        attempt = Attempt.objects.create(user=user, quiz=quiz, question_ids=quiz.draw_question_ids())
        before = list(attempt.question_ids)
        self.ok(self.patch(f"quizzes/{quiz.pk}/", {"shuffle": False, "questions_per_student": None}))
        attempt.refresh_from_db()
        self.assertEqual(attempt.question_ids, before)


# --------------------------------------------------------------------------- migration


class MigrationTests(TransactionTestCase):
    """0010 adds the fields; attempts that exist get an empty list (the whole quiz)."""

    serialized_rollback = True  # put the migrations' own rows back for later tests
    BEFORE = [("quiz", "0009_activities_need_checkin")]
    AFTER = [("quiz", "0010_question_sets")]

    def migrate(self, targets):
        executor = MigrationExecutor(connection)
        executor.migrate(targets)
        return MigrationExecutor(connection).loader.project_state(targets).apps

    def to_latest(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())

    def test_existing_rows_get_the_defaults(self):
        self.addCleanup(self.to_latest)
        old = self.migrate(self.BEFORE)
        OldUser = old.get_model(*User._meta.label.split("."))
        OldWorkshop, OldQuiz = old.get_model("quiz", "Workshop"), old.get_model("quiz", "Quiz")
        OldQuestion, OldAttempt = old.get_model("quiz", "Question"), old.get_model("quiz", "Attempt")
        self.assertFalse(hasattr(OldAttempt, "question_ids"))
        from django.utils import timezone

        workshop = OldWorkshop.objects.create(name="Old", slug="old-workshop")
        quiz = OldQuiz.objects.create(workshop=workshop, title="Old quiz", opens_at=timezone.now())
        for order in (1, 2, 3):
            OldQuestion.objects.create(quiz=quiz, text=f"Old {order}?", order=order)
        users = [OldUser.objects.create(username=f"old{i}@example.com") for i in range(2)]
        running = OldAttempt.objects.create(user=users[0], quiz=quiz)
        done = OldAttempt.objects.create(
            user=users[1], quiz=quiz, submitted_at=timezone.now(), score=2, max_score=3
        )

        new = self.migrate(self.AFTER)
        NewAttempt, NewQuiz = new.get_model("quiz", "Attempt"), new.get_model("quiz", "Quiz")
        self.assertEqual(
            list(NewAttempt.objects.order_by("pk").values_list("pk", "question_ids")),
            [(running.pk, []), (done.pk, [])],
        )
        migrated = NewQuiz.objects.get(pk=quiz.pk)
        self.assertIs(migrated.shuffle, False)
        self.assertIsNone(migrated.questions_per_student)

        # With the real models: old attempts follow the whole quiz, as before.
        self.to_latest()
        attempt = Attempt.objects.get(pk=done.pk)
        self.assertEqual(attempt.question_ids, [])
        self.assertFalse(attempt.has_own_questions)
        self.assertEqual(len(attempt.questions()), 3)
        self.assertTrue(all(attempt.may_answer(q.pk) for q in attempt.questions()))
        attempt.grade()
        self.assertEqual(attempt.max_score, 3)
        self.assertEqual((attempt.score, Attempt.objects.get(pk=running.pk).question_ids), (0, []))
