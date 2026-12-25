"""Results as CSV for organisers (Excel-friendly). Staff only: these include emails."""

import csv
import re

from django.contrib.auth import get_user_model
from django.http import HttpResponse
from django.utils import timezone
from django.utils.text import slugify

from .models import Answer, Attempt, Attendance, Quiz, QuizEntry, StudentProfile, display_tenths
from .views import ranked_attempts, workshop_standings

BOM = "﻿"  # makes Excel read the file as UTF-8, so Devanagari names survive


def _safe(value):
    """Text a student typed, made safe to open in a spreadsheet.

    A cell starting with = + - @ is run as a formula by Excel; a leading quote stops that.
    """
    value = "" if value is None else str(value)
    if value and value[0] in "=+-@\t\r":
        return "'" + value
    return value


def _when(dt):
    return timezone.localtime(dt).strftime("%Y-%m-%d %H:%M:%S") if dt else ""


def _seconds(ms):
    return f"{display_tenths(ms) / 10:.1f}"  # the same rounding as the leaderboard


def _name(first_name, username):
    return first_name or username.split("@")[0]


def csv_response(filename, rows):
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response.write(BOM)
    csv.writer(response).writerows(rows)
    return response


def _filename(*parts):
    stem = "-".join(filter(None, (slugify(p) for p in parts)))
    return (re.sub(r"-+", "-", stem)[:120] or "results") + ".csv"


def quiz_results_rows(quiz):
    """One row per student for one quiz, best first, then anyone still answering.

    Same people and order as the quiz leaderboard: staff are left out; score, then
    time taken, then earlier submit.
    """
    quiz.finalize_expired()
    questions = list(quiz.questions.prefetch_related("choices"))
    header = [
        "Rank", "Name", "Email", "Phone", "Score", "Out of", "Time taken (seconds)",
        "Entered (Nepal time)", "Started (Nepal time)", "Submitted (Nepal time)",
    ] + [f"Q{i}: {q.text}" for i, q in enumerate(questions, start=1)]

    # The board's own rows and ranks (ties share a place: 1, 1, 3), read fresh.
    done = ranked_attempts(quiz, fresh=True)
    working = list(
        Attempt.objects.filter(quiz=quiz, user__is_staff=False, submitted_at__isnull=True)
        .select_related("user")
        .order_by("started_at", "id")
    )
    entries = list(
        QuizEntry.objects.filter(quiz=quiz, user__is_staff=False).select_related("user")
    )
    entered_at = {e.user_id: e.created_at for e in entries}
    picked = {}
    for attempt_id, question_id, text, correct in Answer.objects.filter(
        attempt__quiz=quiz, attempt__user__is_staff=False
    ).values_list("attempt_id", "question_id", "choice__text", "choice__is_correct"):
        picked[attempt_id, question_id] = ("Correct: " if correct else "Wrong: ") + text

    def answers(attempt):
        return [
            picked.get((attempt.pk, q.pk), "Not answered")
            if attempt.may_answer(q.pk) else "Not in their set"
            for q in questions
        ]

    phones = _phones([a.user_id for a in done + working] + [e.user_id for e in entries])
    rows = [header]
    for a in done:
        rows.append(
            [
                a.rank,
                _safe(_name(a.user.first_name, a.user.username)),
                _safe(a.user.email or a.user.username),
                phones.get(a.user_id, ""),
                a.score,
                a.max_score,
                _seconds(a.duration_ms),
                _when(entered_at.get(a.user_id)),
                _when(a.started_at),
                _when(a.submitted_at),
                *answers(a),
            ]
        )
    for a in working:
        rows.append(
            [
                "",
                _safe(_name(a.user.first_name, a.user.username)),
                _safe(a.user.email or a.user.username),
                phones.get(a.user_id, ""),
                "", "", "",
                _when(entered_at.get(a.user_id)),
                _when(a.started_at),
                "still answering",
                *answers(a),
            ]
        )
    # The attendance list: students who entered but never started the quiz.
    took = {a.user_id for a in done} | {a.user_id for a in working}
    for e in entries:
        if e.user_id not in took:
            rows.append(
                [
                    "",
                    _safe(_name(e.user.first_name, e.user.username)),
                    _safe(e.user.email or e.user.username),
                    phones.get(e.user_id, ""),
                    "", "", "",
                    _when(e.created_at),
                    "",
                    "entered, did not take the quiz",
                    *["" for _ in questions],
                ]
            )
    return rows


def quiz_results_csv(quiz):
    name = _filename(quiz.workshop.name, f"day-{quiz.day}", quiz.title, "results")
    return csv_response(name, quiz_results_rows(quiz))


def workshop_results_rows(workshop):
    """One row per student for a workshop: totals, then the score in each quiz.

    The rows and ranks of the workshop standings page (published quizzes only,
    staff left out; total score, then total time; ties share a place).
    """
    quizzes = list(Quiz.objects.filter(workshop=workshop, is_published=True))
    header = [
        "Rank", "Name", "Email", "Phone", "Total score", "Total time (seconds)", "Quizzes taken",
    ] + [f"Day {q.day}: {q.title}" for q in quizzes]

    standings = workshop_standings(workshop)
    per_quiz = {
        (user_id, quiz_id): score
        for user_id, quiz_id, score in Attempt.objects.filter(
            quiz__in=[q.pk for q in quizzes], submitted_at__isnull=False, user__is_staff=False
        )
        .order_by()
        .values_list("user_id", "quiz_id", "score")
    }
    emails = dict(
        get_user_model()
        .objects.filter(pk__in=[r["user_id"] for r in standings])
        .values_list("pk", "email")
    )
    phones = _phones(emails)
    rows = [header]
    for r in standings:
        rows.append(
            [
                r["rank"],
                _safe(r["name"]),
                _safe(emails.get(r["user_id"]) or r["user__username"]),
                phones.get(r["user_id"], ""),
                r["score"],
                _seconds(r["duration_ms"]),
                r["quizzes"],
                *[per_quiz.get((r["user_id"], q.pk), "") for q in quizzes],
            ]
        )
    return rows


def workshop_results_csv(workshop):
    return csv_response(_filename(workshop.name, "standings"), workshop_results_rows(workshop))


def _phones(user_ids):
    """{user id: phone} for the students who gave one, in one query. For organisers only."""
    return dict(
        StudentProfile.objects.filter(user_id__in=list(user_ids), phone__isnull=False)
        .values_list("user_id", "phone")
    )


def attendance_rows(attendance):
    """One row per student per day for a queryset of Attendance, newest first.

    Staff accounts are left out. The check-in secret and codes are never exported.
    """
    rows = [["Programme", "Day", "Name", "Email", "Phone", "Recorded at (Nepal time)", "How"]]
    records = list(
        attendance.filter(user__is_staff=False)
        .select_related("user", "workshop")
        .order_by("-day", "workshop__name", "created_at", "id")
    )
    phones = _phones([a.user_id for a in records])
    for a in records:
        rows.append(
            [
                _safe(a.workshop.name),
                a.day.isoformat(),
                _safe(_name(a.user.first_name, a.user.username)),
                _safe(a.user.email or a.user.username),
                phones.get(a.user_id, ""),
                _when(a.created_at),
                a.get_source_display(),
            ]
        )
    return rows


def attendance_csv(attendance, workshop=None):
    name = _filename(workshop.name if workshop else "", "attendance")
    return csv_response(name, attendance_rows(attendance))


def workshop_attendance_csv(workshop):
    return attendance_csv(Attendance.objects.filter(workshop=workshop), workshop)
