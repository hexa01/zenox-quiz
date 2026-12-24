"""Organiser-only pages and the checks behind them.

Nothing here has a URL of its own: quiz/admin.py exposes these through the admin
(Unfold actions), so every one of them sits behind the admin's staff login.
"""

import io
import re
from datetime import timedelta

from django import forms
from django.contrib import messages
from django.db import transaction
from django.db.models import Count, Max, Q
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.safestring import mark_safe
from unfold.widgets import INPUT_CLASSES, UnfoldAdminTextareaWidget, UnfoldBooleanWidget

from .forms import parse_questions
from .models import (
    Attempt, Choice, Question, Quiz, Workshop, checked_in_counts, checkin_window_seconds,
    clear_leaderboard_cache, entry_counts,
)

ERROR, WARNING, INFO = "error", "warning", "info"


# ---------- checks ----------


def _short(text, length=60):
    text = " ".join(text.split())
    return text if len(text) <= length else text[: length - 1] + "…"


def question_problem(n_choices, n_correct):
    """What stops a question being usable, as a phrase, or None if it is fine."""
    if n_choices < 2:
        return "has no choices" if n_choices == 0 else "has only one choice"
    if n_correct == 0:
        return "has no correct answer marked"
    if n_correct > 1:
        return f"has {n_correct} correct answers marked (only one can be correct)"
    return None


def _question_set_checks(quiz, questions):
    """Notes about the pool: [(level, text)]. Never an error: the quiz still works."""
    each = quiz.questions_per_student
    if each is None or not questions:
        return []
    found = []
    if each >= len(questions):
        found.append(
            (
                WARNING,
                f"Each student is meant to get {each} questions but the quiz has "
                f"{len(questions)}, so everyone gets all of them. Add more questions to make a pool.",
            )
        )
    else:
        found.append((INFO, f"Each student gets {each} of the {len(questions)} questions, picked at random."))
        if len({q.points for q in questions}) > 1:
            found.append(
                (
                    WARNING,
                    "The questions are worth different points, so students can get sets with "
                    "different totals. The leaderboard ranks by points scored: give every "
                    "question the same points to keep it fair.",
                )
            )
    return found


def quiz_checks(quiz):
    """Pre-flight list for one quiz: [(level, text)]. Errors stop it being opened."""
    found = []
    questions = list(
        quiz.questions.annotate(
            n_choices=Count("choices"),
            n_correct=Count("choices", filter=Q(choices__is_correct=True)),
        )
    )
    if not questions:
        found.append((ERROR, "There are no questions yet. Add them with “Import questions”."))
    for number, q in enumerate(questions, start=1):
        problem = question_problem(q.n_choices, q.n_correct)
        if problem:
            found.append((ERROR, f"Question {number} (“{_short(q.text)}”) {problem}."))
    found.extend(_question_set_checks(quiz, questions))
    if quiz.time_limit_minutes > quiz.open_minutes:
        found.append(
            (
                WARNING,
                f"Each student's timer is {quiz.time_limit_minutes} minutes but the quiz is only "
                f"open for {quiz.open_minutes}. Nobody will get the full time.",
            )
        )
    if not quiz.workshop.is_active:
        found.append(
            (
                WARNING,
                f"The workshop “{quiz.workshop.name}” is hidden from students. "
                "“Open now” will make it visible.",
            )
        )
    found.extend(_entry_checks(quiz))
    if not quiz.is_published:
        if quiz.opens_at <= timezone.now():
            found.append(
                (
                    WARNING,
                    "The opening time has already passed and the quiz is not published. "
                    "Set a new time, or use “Open now” when the class is ready.",
                )
            )
        found.append((INFO, "Not published yet: students cannot see this quiz."))
    return found


def _hm(dt):
    return timezone.localtime(dt).strftime("%H:%M")


def checkin_checks(quiz):
    """What "Activities need check-in" means for this quiz today: [(level, text)].

    Empty when the programme does not need check-in. Otherwise one INFO line with
    today's number, and a WARNING when nobody could check in today, because then
    no student could start. Kept out of quiz_checks(): it is about the day, not
    about whether the quiz is put together properly.
    """
    workshop = quiz.workshop
    if not workshop.activities_need_checkin:
        return []
    n = checked_in_counts([workshop])[workshop.pk]
    found = [
        (
            INFO,
            "Students must check in today before they can start this quiz. "
            f"{n} student{' has' if n == 1 else 's have'} checked in today.",
        )
    ]
    today = timezone.localdate()
    if workshop.checkin_mode == Workshop.CHECKIN_OFF:
        found.append(
            (
                WARNING,
                f"Check-in is switched off for “{workshop.name}”, so nobody can check in "
                "and no student could start this quiz. Choose a check-in mode there, or "
                "switch off “Activities need check-in”.",
            )
        )
    elif not workshop.starts_on <= today <= workshop.last_day:
        found.append(
            (
                WARNING,
                f"Check-in is not open today: “{workshop.name}” runs {workshop.date_label}. "
                "Nobody can check in today, so no student could start this quiz.",
            )
        )
    return found


def entered_count(quiz):
    """Students who entered this quiz (staff are not counted)."""
    return entry_counts([quiz.pk])[quiz.pk]


def _entry_checks(quiz):
    if not quiz.requires_entry:
        return []
    found = []
    if quiz.entry_minutes < 1:
        found.append(
            (ERROR, "Entry is set to stay open for 0 minutes, so nobody could enter. "
                    "Give it at least 1 minute.")
        )
    if quiz.entry_opens_at >= quiz.closes_at:
        found.append(
            (ERROR, f"Entry opens ({_hm(quiz.entry_opens_at)}) after the quiz has closed "
                    f"({_hm(quiz.closes_at)}), so nobody could take it. Fix the times.")
        )
    elif quiz.entry_opens_at + timedelta(minutes=quiz.entry_minutes) > quiz.closes_at:
        found.append(
            (WARNING, "Entry is set to stay open until after the quiz closes. It will end "
                      f"when the quiz closes, at {_hm(quiz.closes_at)}.")
        )
    if quiz.entry_status == "closed" and not quiz.is_closed and entered_count(quiz) == 0:
        found.append(
            (WARNING, "Entry has closed and no student entered, so nobody can start this "
                      "quiz. Use “Open entry now” again, or add students under “Quiz entries”.")
        )
    return found


def day_summary(quiz):
    """The quiz's day in one line of Nepal time, for a sanity check at a glance."""
    parts = []
    if quiz.requires_entry:
        parts.append(f"Entry {_hm(quiz.entry_opens_at)} to {_hm(quiz.entry_closes_at)}.")
    else:
        parts.append("No entry step: any student can start while the quiz is open.")
    parts.append(f"Quiz {_hm(quiz.opens_at)} to {_hm(quiz.closes_at)}.")
    parts.append(
        f"Each student gets {quiz.time_limit_minutes} minute"
        f"{'' if quiz.time_limit_minutes == 1 else 's'}."
    )
    return timezone.localtime(quiz.opens_at).strftime("%a %d %b %Y") + ": " + " ".join(parts)


def open_warnings(quiz):
    """What an organiser should know before opening this quiz right now."""
    warnings = []
    n_attempts = quiz.attempts.count()
    if n_attempts:
        warnings.append(
            f"This quiz already has {n_attempts} attempt{'' if n_attempts == 1 else 's'}. "
            "Those students cannot take it again, and their results stay on the leaderboard "
            "next to the new ones. For a real rerun, go back and use “Delete all attempts” first."
        )
    if quiz.requires_entry:
        entered, state = entered_count(quiz), quiz.entry_status
        if state == "upcoming":
            warnings.append(
                "Entry has not opened yet. Students have to enter before they can start, so "
                "right now nobody could start this quiz. Use “Open entry now” first."
            )
        elif entered == 0:
            warnings.append(
                "Nobody has entered this quiz yet, so no student will be able to start it."
            )
        elif state == "open":
            warnings.append(
                f"Entry is still open until {_hm(quiz.entry_closes_at)}. {entered} "
                f"student{' has' if entered == 1 else 's have'} entered; anyone who has not "
                "entered cannot start."
            )
    warnings += [text for level, text in checkin_checks(quiz) if level == WARNING]
    if quiz.is_live:
        warnings.append("This quiz is already open. Opening it again restarts its open window.")
    if not quiz.workshop.is_active:
        warnings.append(
            f"The workshop “{quiz.workshop.name}” is hidden from students. "
            "Opening this quiz makes the workshop visible."
        )
    return warnings


def blocking_problems(quiz):
    return [text for level, text in quiz_checks(quiz) if level == ERROR]


def attempt_counts(quiz):
    """(started, submitted) by students; staff test runs are not counted."""
    counts = Attempt.objects.filter(quiz=quiz, user__is_staff=False).aggregate(
        started=Count("id"), submitted=Count("submitted_at")
    )
    return counts["started"], counts["submitted"]


# ---------- opening and closing ----------


def open_quiz_now(quiz):
    """Publish the quiz and start its open window this instant."""
    now = timezone.now()
    Quiz.objects.filter(pk=quiz.pk).update(opens_at=now, is_published=True)
    quiz.opens_at, quiz.is_published = now, True
    if not quiz.workshop.is_active:
        quiz.workshop.is_active = True
        quiz.workshop.save(update_fields=["is_active"])
    clear_leaderboard_cache(quiz)


def close_quiz_now(quiz):
    """End the open window this instant.

    The window is moved so that it ends now and "open for (minutes)" keeps the value
    the organiser set. Students still answering are finalized by the usual rules,
    with whatever they had picked.
    """
    now = timezone.now()
    opens_at = now - timedelta(minutes=quiz.open_minutes)
    Quiz.objects.filter(pk=quiz.pk).update(opens_at=opens_at)
    quiz.opens_at = opens_at
    clear_leaderboard_cache(quiz)


def _context(request, model_admin, quiz, **extra):
    return {
        **model_admin.admin_site.each_context(request),
        "opts": model_admin.model._meta,
        "quiz": quiz,
        "back_url": reverse("admin:quiz_quiz_change", args=[quiz.pk]),
        **extra,
    }


def _next(request, fallback):
    url = request.POST.get("next") or request.GET.get("next") or ""
    if url and url_has_allowed_host_and_scheme(url, allowed_hosts={request.get_host()}):
        return url
    return fallback


def open_now_view(request, model_admin, quiz):
    change_url = reverse("admin:quiz_quiz_change", args=[quiz.pk])
    back = _next(request, change_url)
    problems = blocking_problems(quiz)
    if problems:
        messages.error(
            request,
            f"“{quiz.title}” was not opened. Fix this first: " + " ".join(problems),
        )
        return redirect(change_url)
    # Anything worth a second look (old results, entry not finished) needs an explicit yes.
    warnings = open_warnings(quiz)
    needs_confirm = bool(warnings)
    if request.method == "POST" and (not needs_confirm or request.POST.get("confirm") == "yes"):
        open_quiz_now(quiz)
        closes = timezone.localtime(quiz.closes_at).strftime("%H:%M")
        messages.success(
            request,
            f"“{quiz.title}” is open now. It closes by itself at {closes} (Nepal time).",
        )
        return redirect(back)
    notes = [
        f"Students can start straight away. The quiz stays open for {quiz.open_minutes} "
        f"minutes and each student gets {quiz.time_limit_minutes} minutes.",
    ]
    notes += [text for level, text in checkin_checks(quiz) if level == INFO]
    return render(
        request,
        "admin/quiz/confirm.html",
        _context(
            request,
            model_admin,
            quiz,
            title=f"Open “{quiz.title}” now?",
            notes=notes,
            warnings=warnings,
            submit_label="Open now",
            cancel_label="Not yet",
            next=back,
            back_url=back,
        ),
    )


def close_now_view(request, model_admin, quiz):
    change_url = reverse("admin:quiz_quiz_change", args=[quiz.pk])
    back = _next(request, change_url)
    if not quiz.is_live:
        messages.warning(request, f"“{quiz.title}” is not open, so there is nothing to close.")
        return redirect(back)
    if request.method == "POST" and request.POST.get("confirm") == "yes":
        close_quiz_now(quiz)
        messages.success(
            request, f"“{quiz.title}” is closed. The answers are now visible to students."
        )
        return redirect(back)
    working = quiz.attempts.filter(submitted_at__isnull=True, user__is_staff=False).count()
    closes = timezone.localtime(quiz.closes_at).strftime("%H:%M")
    warnings = []
    if working:
        warnings.append(
            f"{working} student{' is' if working == 1 else 's are'} still answering. "
            "Their quiz ends immediately; the answers they have already picked are counted."
        )
    return render(
        request,
        "admin/quiz/confirm.html",
        _context(
            request,
            model_admin,
            quiz,
            title=f"Close “{quiz.title}” now?",
            notes=[
                f"It would close by itself at {closes} (Nepal time). Closing now stops new "
                "students from starting and shows the correct answers to everyone.",
            ],
            warnings=warnings,
            submit_label="Close now",
            cancel_label="Keep it open",
            danger=True,
            next=back,
            back_url=back,
        ),
    )


# ---------- entry window ----------


def open_entry_now(quiz):
    """Start the entry window this instant; publish so students can see the quiz."""
    now = timezone.now()
    minutes = quiz.entry_minutes if quiz.entry_minutes >= 1 else 15
    Quiz.objects.filter(pk=quiz.pk).update(
        entry_opens_at=now, entry_minutes=minutes, is_published=True
    )
    quiz.entry_opens_at, quiz.entry_minutes, quiz.is_published = now, minutes, True
    if not quiz.workshop.is_active:
        quiz.workshop.is_active = True
        quiz.workshop.save(update_fields=["is_active"])


def close_entry_now(quiz):
    """End the entry window this instant, keeping "entry open for (minutes)" as set."""
    opens = timezone.now() - timedelta(minutes=quiz.entry_minutes)
    Quiz.objects.filter(pk=quiz.pk).update(entry_opens_at=opens)
    quiz.entry_opens_at = opens


def open_entry_view(request, model_admin, quiz):
    change_url = reverse("admin:quiz_quiz_change", args=[quiz.pk])
    back = _next(request, change_url)
    now = timezone.now()
    if quiz.closes_at <= now:
        messages.error(
            request,
            f"Entry for “{quiz.title}” was not opened: the quiz's own closing time "
            f"({timezone.localtime(quiz.closes_at):%a %d %b, %H:%M}) has already passed. "
            "Set “Opens at” to when the quiz will run, save, then open entry.",
        )
        return redirect(change_url)
    minutes = quiz.entry_minutes if quiz.entry_minutes >= 1 else 15
    ends = min(now + timedelta(minutes=minutes), quiz.closes_at)
    entered = entered_count(quiz)
    warnings = []
    if entered:
        warnings.append(
            f"{entered} student{' has' if entered == 1 else 's have'} already entered. They "
            "stay entered; this gives everyone else another chance to enter."
        )
    if not quiz.is_published or not quiz.workshop.is_active:
        if quiz.opens_at <= now:
            # Its own opening time has passed, so publishing it makes it live at once.
            warnings.append(
                "This quiz is hidden from students at the moment, and its opening time "
                f"({_hm(quiz.opens_at)}) has already passed. Opening entry publishes it (and "
                "makes its workshop visible), which opens the questions to students straight "
                f"away, until {_hm(quiz.closes_at)}. To open only entry, go back and set "
                "“Opens at” to a later time first."
            )
        else:
            warnings.append(
                "This quiz is hidden from students at the moment. Opening entry publishes it "
                "(and makes its workshop visible) so they can find it. The questions stay "
                "hidden until the quiz itself opens."
            )
    if ends < now + timedelta(minutes=minutes):
        warnings.append(
            f"The quiz closes at {_hm(quiz.closes_at)}, so entry will end then, not after "
            f"{minutes} minutes."
        )
    if request.method == "POST" and (not warnings or request.POST.get("confirm") == "yes"):
        open_entry_now(quiz)
        messages.success(
            request,
            f"Entry for “{quiz.title}” is open until {_hm(quiz.entry_closes_at)} (Nepal time). "
            "Ask students to press “Enter quiz” now.",
        )
        return redirect(back)
    return render(
        request,
        "admin/quiz/confirm.html",
        _context(
            request,
            model_admin,
            quiz,
            title=f"Open entry for “{quiz.title}” now?",
            notes=[
                f"Students will see an “Enter quiz” button until {_hm(ends)} (Nepal time). "
                "Only students who press it can start the quiz later; anyone who arrives "
                "after that is told entry is over.",
                f"The quiz itself is set to open at {_hm(quiz.opens_at)} on "
                f"{timezone.localtime(quiz.opens_at):%a %d %b}. Opening entry does not change that.",
            ],
            warnings=warnings,
            submit_label="Open entry now",
            cancel_label="Not yet",
            next=back,
            back_url=back,
        ),
    )


def close_entry_view(request, model_admin, quiz):
    change_url = reverse("admin:quiz_quiz_change", args=[quiz.pk])
    back = _next(request, change_url)
    if quiz.entry_status != "open":
        messages.warning(request, f"Entry for “{quiz.title}” is not open, so there is nothing to close.")
        return redirect(back)
    if request.method == "POST" and request.POST.get("confirm") == "yes":
        close_entry_now(quiz)
        messages.success(
            request,
            f"Entry for “{quiz.title}” is closed. {entered_count(quiz)} entered.",
        )
        return redirect(back)
    entered = entered_count(quiz)
    return render(
        request,
        "admin/quiz/confirm.html",
        _context(
            request,
            model_admin,
            quiz,
            title=f"Close entry for “{quiz.title}” now?",
            notes=[
                f"{entered} student{' has' if entered == 1 else 's have'} entered. Entry would "
                f"close by itself at {_hm(quiz.entry_closes_at)} (Nepal time).",
                "After you close it, students who have not entered see “Entry for this quiz "
                "is over.” and cannot take this quiz. You can still add a late student by "
                "hand under “Quiz entries”.",
            ],
            submit_label="Close entry now",
            cancel_label="Keep it open",
            danger=True,
            next=back,
            back_url=back,
        ),
    )


# ---------- bulk import with a check step ----------

EXAMPLE = """Q: What does LLM stand for?
* Large Language Model
- Long Logic Machine
- Linear Learning Method
E: LLMs are neural networks trained on large amounts of text."""


class ImportForm(forms.Form):
    text = forms.CharField(
        label="Questions",
        widget=UnfoldAdminTextareaWidget(
            attrs={"rows": 16, "spellcheck": "false", "class": "font-mono", "placeholder": EXAMPLE}
        ),
        error_messages={"required": "Paste at least one question."},
    )
    replace = forms.BooleanField(
        required=False,
        label="Replace the questions this quiz already has",
        widget=UnfoldBooleanWidget(),
    )


def _located_errors(errors, text):
    """Parser messages with their line number and the offending line pulled out."""
    lines = text.splitlines()
    located = []
    for message in errors:
        match = re.match(r"(?:Line|Question on line) (\d+): (.*)", message, re.S)
        if match:
            number = int(match.group(1))
            source = lines[number - 1].strip() if 0 < number <= len(lines) else ""
            located.append({"line": number, "source": source, "message": match.group(2)})
        else:
            located.append({"line": None, "source": "", "message": message})
    return sorted(located, key=lambda e: e["line"] or 0)


def import_view(request, model_admin, quiz):
    """Paste questions, check them, then import. Nothing is saved until "Import"."""
    form = ImportForm(request.POST or None)
    existing = list(quiz.questions.values_list("text", flat=True))
    errors, preview, checked = [], [], False
    if request.method == "POST" and form.is_valid():
        text = form.cleaned_data["text"]
        parsed, raw_errors = parse_questions(text)
        errors = _located_errors(raw_errors, text)
        replace = form.cleaned_data["replace"]
        if not errors and "_import" in request.POST:
            with transaction.atomic():
                if replace:
                    quiz.questions.all().delete()
                # After the last existing question, also when their numbers have gaps.
                start = max(
                    quiz.questions.count(), quiz.questions.aggregate(m=Max("order"))["m"] or 0
                )
                for i, item in enumerate(parsed, start=1):
                    question = Question.objects.create(
                        quiz=quiz,
                        text=item["text"],
                        explanation=item["explanation"],
                        order=start + i,
                    )
                    Choice.objects.bulk_create(
                        Choice(question=question, text=choice, is_correct=ok)
                        for choice, ok in item["choices"]
                    )
                quiz.regrade()
            total = quiz.questions.count()
            messages.success(
                request,
                f"Imported {len(parsed)} question{'' if len(parsed) == 1 else 's'} into "
                f"“{quiz.title}”. It now has {total}.",
            )
            return redirect("admin:quiz_quiz_change", quiz.pk)
        checked = True
        known = set() if replace else {" ".join(t.split()).lower() for t in existing}
        for item in parsed:
            key = " ".join(item["text"].split()).lower()
            preview.append({**item, "duplicate": key in known})
            known.add(key)
    n_attempts = quiz.attempts.count()
    return render(
        request,
        "admin/quiz/import.html",
        _context(
            request,
            model_admin,
            quiz,
            title=f"Import questions into “{quiz.title}”",
            form=form,
            errors=errors,
            preview=preview,
            checked=checked,
            ready=checked and not errors,
            n_duplicates=sum(1 for p in preview if p["duplicate"]),
            n_existing=len(existing),
            n_attempts=n_attempts,
            example=EXAMPLE,
        ),
    )


# ---------- moving a workshop's quiz dates ----------


class ShiftDatesForm(forms.Form):
    first_date = forms.DateField(
        label="Date of the first quiz",
        widget=forms.DateInput(attrs={"type": "date", "class": " ".join(INPUT_CLASSES)}),
        error_messages={"required": "Choose a date.", "invalid": "Choose a date."},
    )


def movable_quizzes(workshop):
    """Quizzes nobody has entered or taken yet, earliest first. The others keep their dates."""
    return list(
        workshop.quizzes.annotate(
            n_attempts=Count("attempts", distinct=True), n_entries=Count("entries", distinct=True)
        )
        .filter(n_attempts=0, n_entries=0)
        .order_by("opens_at", "id")
    )


def shift_quiz_dates(workshop, first_date):
    """Move the untaken quizzes by whole days so the earliest falls on first_date.

    Times of day and the gaps between quizzes stay as they are. Returns how many moved.
    """
    quizzes = movable_quizzes(workshop)
    if not quizzes:
        return 0
    days = (first_date - timezone.localtime(quizzes[0].opens_at).date()).days
    with transaction.atomic():
        for quiz in quizzes:
            quiz.opens_at += timedelta(days=days)
            if quiz.entry_opens_at is not None:
                quiz.entry_opens_at += timedelta(days=days)
            quiz.save(update_fields=["opens_at", "entry_opens_at"])
        if not workshop.quizzes.exclude(pk__in=[q.pk for q in quizzes]).exists():
            if workshop.ends_on:  # an event of several days keeps its length
                workshop.ends_on = first_date + (workshop.last_day - workshop.starts_on)
            workshop.starts_on = first_date
            workshop.save(update_fields=["starts_on", "ends_on"])
    return len(quizzes)


def shift_dates_view(request, model_admin, workshop):
    change_url = reverse("admin:quiz_workshop_change", args=[workshop.pk])
    quizzes = movable_quizzes(workshop)
    kept = workshop.quizzes.count() - len(quizzes)
    form = ShiftDatesForm(
        request.POST or None, initial={"first_date": timezone.localdate()}
    )
    if request.method == "POST" and form.is_valid():
        moved = shift_quiz_dates(workshop, form.cleaned_data["first_date"])
        if moved:
            messages.success(
                request,
                f"Moved {moved} quiz{'' if moved == 1 else 'zes'}: the first is now on "
                f"{form.cleaned_data['first_date']:%A %d %B %Y}. Check the times below.",
            )
        else:
            messages.warning(request, "No dates were changed.")
        return redirect(change_url)
    return render(
        request,
        "admin/quiz/shift_dates.html",
        {
            **model_admin.admin_site.each_context(request),
            "opts": model_admin.model._meta,
            "title": f"Move the quiz dates of “{workshop.name}”",
            "workshop": workshop,
            "quizzes": quizzes,
            "kept": kept,
            "form": form,
            "back_url": change_url,
        },
    )



# ---------- check-in QR code ----------


def checkin_scan_url(request, workshop):
    """The full address a student's phone opens, with the code that is good right now.

    Built from the request, so it carries the host and scheme the organiser is
    using (behind the proxy too, when the forwarded-protocol setting is on).
    """
    url = reverse("checkin_scan", args=[workshop.slug])
    code = workshop.current_code()
    return request.build_absolute_uri(url + (f"?c={code}" if code else ""))


def qr_svg(text):
    """A QR code for `text` as inline SVG that scales to its box. Nothing is written to disk."""
    import segno  # pure Python; only this page needs it

    out = io.BytesIO()
    segno.make(text, error="m").save(
        out, kind="svg", scale=1, border=3, xmldecl=False, svgns=True, nl=False,
        omitsize=True, dark="#000", light="#fff",
    )
    return mark_safe(out.getvalue().decode("utf-8"))


def _checked_in_label(workshop):
    n = checked_in_counts([workshop.pk])[workshop.pk]
    return f"{n} checked in today"


def checkin_qr_view(request, model_admin, workshop):
    """The page with the QR code: to print (printed mode) or to leave on a screen (changing mode)."""
    change_url = reverse("admin:quiz_workshop_change", args=[workshop.pk])
    needs_code = workshop.checkin_needs_code
    return render(
        request,
        "admin/quiz/checkin_qr.html",
        {
            **model_admin.admin_site.each_context(request),
            "opts": model_admin.model._meta,
            "title": f"Check-in QR for “{workshop.name}”",
            "workshop": workshop,
            "mode": workshop.checkin_mode,
            "svg": qr_svg(checkin_scan_url(request, workshop)) if needs_code else "",
            "seconds_left": workshop.checkin_seconds_left(),
            "window": checkin_window_seconds(),
            "count_label": _checked_in_label(workshop),
            "open_today": workshop.checkin_open_today,
            "code_url": reverse("admin:quiz_workshop_checkin_code", args=[workshop.pk]),
            "new_code_url": reverse("admin:quiz_workshop_new_code_detail", args=[workshop.pk]),
            "attendance_url": reverse("admin:quiz_attendance_changelist")
            + f"?workshop__id__exact={workshop.pk}",
            "setting_url": change_url + "#id_checkin_mode",
            "back_url": change_url,
        },
    )


def checkin_code_json(request, workshop):
    """What the screen at the stall asks for every few seconds. Staff only (see admin.py)."""
    if workshop.checkin_mode != Workshop.CHECKIN_ROTATING:
        data = {"reload": True}  # the mode was changed: the page has to be drawn again
    else:
        data = {
            "svg": qr_svg(checkin_scan_url(request, workshop)),
            "seconds_left": workshop.checkin_seconds_left(),
            "window": checkin_window_seconds(),
            "count_label": _checked_in_label(workshop),
        }
    response = JsonResponse(data)
    response["Cache-Control"] = "no-store"
    return response


def new_code_view(request, model_admin, workshop):
    """Replace the check-in secret, after a confirmation. Old codes stop working."""
    back = reverse("admin:quiz_workshop_checkin_qr_detail", args=[workshop.pk])
    if request.method == "POST" and request.POST.get("confirm") == "yes":
        workshop.renew_checkin_secret()
        messages.success(
            request,
            f"“{workshop.name}” has a new check-in code. Print the QR code again if you "
            "use a printed one.",
        )
        return redirect(back)
    return render(
        request,
        "admin/quiz/confirm.html",
        {
            **model_admin.admin_site.each_context(request),
            "opts": model_admin.model._meta,
            "title": f"Make a new check-in code for “{workshop.name}”?",
            "notes": [
                "Use this when the QR code or its link has been passed around. The code "
                "changes straight away."
            ],
            "warnings": [
                "Every QR code printed so far stops working. Print it again and replace "
                "the posters at the stall."
            ],
            "after": "Students who have already checked in stay checked in.",
            "submit_label": "Make a new code",
            "cancel_label": "Keep the current code",
            "danger": True,
            "back_url": back,
        },
    )
