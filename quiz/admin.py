from django import forms
from django.contrib import admin, messages
from django.contrib.auth import get_user_model
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Count, F, IntegerField, OuterRef, Q, Subquery, Sum
from django.db.models.functions import Coalesce
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html
from django.utils.text import Truncator
from unfold.admin import ModelAdmin, TabularInline
from unfold.contrib.filters.admin import RelatedDropdownFilter
from unfold.decorators import action, display
from unfold.enums import ActionVariant
from unfold.forms import AdminPasswordChangeForm, UserChangeForm, UserCreationForm

from . import staff_views
from .exports import (
    attendance_csv, quiz_results_csv, workshop_attendance_csv, workshop_results_csv,
)
from .models import (
    Answer, Attempt, Attendance, Choice, Partner, Question, Quiz, QuizEntry, StudentProfile,
    Workshop, WorkshopPartner, clear_leaderboard_cache,
)
from .templatetags.quiz_extras import duration

User = get_user_model()

# The landing page ("Today"): see quiz/admin_site.py and templates/admin/quiz/dashboard.html.
admin.site.index_template = "admin/quiz/dashboard.html"
admin.site.index_title = "Today"

STATUS_COLOURS = {"Live": "success", "Upcoming": "info", "Draft": "warning", "Closed": "default"}
LINK = "font-medium text-primary-600 underline dark:text-primary-500"


def _plural(n, word, many=None):
    return f"{n} {word if n == 1 else many or word + 's'}"


def _quiz_name(quiz):
    return f"Day {quiz.day} · {quiz.title}"


def _workshop_name(quiz):
    return Truncator(quiz.workshop.name).chars(34)


def _object_or_404(queryset, object_id):
    """Like get_object_or_404, and an id that is not a number is a 404 too, not a crash."""
    try:
        return get_object_or_404(queryset, pk=object_id)
    except (ValueError, ValidationError):
        raise Http404("No such page.")


def _regrade_if_taken(model_admin, request, quiz):
    """Tell the organiser that an edit changed scores already given.

    The recalculation itself is done by models.py whenever a question or a choice
    is saved or deleted; this only says so.
    """
    n = quiz.attempts.filter(submitted_at__isnull=False).count()
    if n:
        model_admin.message_user(
            request,
            f"Scores are recalculated for the {_plural(n, 'student')} who already took "
            f"“{quiz.title}”.",
            messages.INFO,
        )


class QuizDropdownFilter(RelatedDropdownFilter):
    """Quiz filter whose labels (which include the workshop name) come from one query."""

    def field_choices(self, field, request, model_admin):
        return [(q.pk, str(q)) for q in Quiz.objects.select_related("workshop")]


class ChoiceInline(TabularInline):
    model = Choice
    extra = 0
    min_num = 2
    verbose_name = "choice"
    verbose_name_plural = "Choices: switch on the one correct answer"

    def get_formset(self, request, obj=None, **kwargs):
        kwargs.setdefault("labels", {"text": "Choice", "is_correct": "Correct answer"})
        return super().get_formset(request, obj, **kwargs)


class QuestionInline(TabularInline):
    model = Question
    fields = ["order", "text", "points", "correct_answer"]
    readonly_fields = ["correct_answer"]
    extra = 0
    verbose_name_plural = "Questions and their choices"
    inlines = [ChoiceInline]  # nested: the answer key can be fixed on the quiz page

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("choices")

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        field = super().formfield_for_dbfield(db_field, request, **kwargs)
        if db_field.name == "text":
            field.widget.attrs.update({"rows": 2})
        return field

    @admin.display(description="Correct answer")
    def correct_answer(self, obj):
        if not obj.pk:
            return "Save first, then add the choices."
        choices = list(obj.choices.all())
        correct = [c.text for c in choices if c.is_correct]
        problem = staff_views.question_problem(len(choices), len(correct))
        if problem:
            return format_html(
                '<span class="font-semibold text-red-700 dark:text-red-400">Needs fixing: {}.</span>',
                problem,
            )
        return correct[0]


@admin.register(Quiz)
class QuizAdmin(ModelAdmin):
    list_display = [
        "title", "workshop", "day_number", "status_label", "opens", "question_count",
        "attempt_count", "is_published",
    ]
    ordering = ["-workshop__starts_on", "workshop_id", "day", "opens_at"]
    list_editable = ["is_published"]
    list_filter = ["workshop", "is_published"]
    list_filter_submit = True
    list_select_related = ["workshop"]
    search_fields = ["title"]
    readonly_fields = ["preflight"]
    fieldsets = [
        (None, {"fields": ["preflight"]}),
        ("Quiz", {"fields": ["workshop", "title", "description", "day"]}),
        (
            "Entry: who is in the room",
            {
                "fields": ["entry_opens_at", "entry_minutes"],
                "description": "Optional. Students press “Enter quiz” during this time, "
                "usually the start of the session. Later, only students who entered can "
                "start the quiz, so latecomers cannot join. Leave “Entry opens at” empty to "
                "let anyone start. Nepal time.",
            },
        ),
        (
            "Quiz: when the questions open",
            {
                "fields": ["opens_at", "open_minutes", "time_limit_minutes", "is_published"],
                "description": "Set separately from entry, usually the end of the session. "
                "Nepal time. In class you can ignore the opening time and press “Open now”.",
            },
        ),
        (
            "Questions each student gets",
            {
                "fields": ["shuffle", "questions_per_student"],
                "description": "Leave both as they are and every student gets all the "
                "questions in the same order. For a quiz students take one after another "
                "(a stall), shuffle and give each student some of a larger pool, for "
                "example 10 of 30. A student's set is fixed when they press Start.",
            },
        ),
    ]
    inlines = [QuestionInline]
    warn_unsaved_form = True
    actions = ["open_now", "regrade", "export_results", "reset_attempts", "clear_entries"]
    actions_detail = [
        "open_entry_detail",
        "close_entry_detail",
        "open_now_detail",
        "close_now_detail",
        "leaderboard_detail",
        "answers_detail",
        {
            "title": "More",
            "icon": "more_horiz",
            "items": [
                "import_detail", "entries_detail", "export_detail", "student_page_detail",
                "regrade_detail", "clear_entries_detail", "reset_detail",
            ],
        },
    ]
    actions_row = [
        "open_entry_detail", "open_now_detail", "close_now_detail", "leaderboard_detail",
        "answers_detail", "import_detail", "entries_detail", "export_detail",
    ]

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .annotate(
                n_questions=Count("questions", distinct=True),
                n_attempts=Count("attempts", distinct=True),
            )
        )

    def get_form(self, request, obj=None, **kwargs):
        kwargs.setdefault(
            "help_texts",
            {
                "opens_at": "Nepal time. A published quiz opens by itself at this time. "
                "“Open now” replaces it with the moment you press the button.",
                "is_published": "Students only see published quizzes. “Open now” publishes for you.",
                "day": "Which day or session of the workshop this quiz belongs to.",
                "entry_opens_at": "When students can start pressing “Enter quiz”. Empty = no "
                "entry step. “Open entry now” sets it to the moment you press the button.",
                "entry_minutes": "How long entry stays open. After that, students who have "
                "not entered cannot take this quiz.",
            },
        )
        kwargs.setdefault("labels", {"is_published": "Published"})
        return super().get_form(request, obj, **kwargs)

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        field = super().formfield_for_dbfield(db_field, request, **kwargs)
        if db_field.name == "description":
            field.widget.attrs.update({"rows": 3})
        if db_field.name == "entry_minutes":
            field.required = False  # empty means the usual 15 minutes
        return field

    def save_model(self, request, obj, form, change):
        if obj.entry_minutes is None:
            obj.entry_minutes = 15
        super().save_model(request, obj, form, change)

    def _quiz(self, object_id):
        return _object_or_404(Quiz.objects.select_related("workshop"), object_id)

    def get_actions_detail(self, request, object_id):
        """Only offer "Open now" / "Close now" when they apply to this quiz."""
        allowed = super().get_actions_detail(request, object_id)
        try:
            quiz = Quiz.objects.select_related("workshop").filter(pk=object_id).first()
        except (ValueError, ValidationError):
            quiz = None  # not a number: the change view answers with its own "not found"
        if quiz is None:
            return allowed
        hide = ["open_now_detail" if quiz.is_live else "close_now_detail"]
        # Students cannot enter a quiz they cannot see: for a hidden quiz the useful
        # button is "Open entry now", which publishes it.
        entry_open = (
            quiz.entry_status == "open" and quiz.is_published and quiz.workshop.is_active
        )
        hide.append("open_entry_detail" if entry_open else "close_entry_detail")
        if quiz.is_live or quiz.is_closed:
            hide.append("open_entry_detail")  # entry belongs before the quiz, not after
        if not quiz.requires_entry:
            hide.append("clear_entries_detail")
        return [a for a in allowed if not a.action_name.endswith(tuple(hide))]

    # ----- columns -----

    @display(description="Status", label=STATUS_COLOURS)
    def status_label(self, obj):
        return obj.status.title()

    @admin.display(description="Day", ordering="day")
    def day_number(self, obj):
        return obj.day

    @admin.display(description="Opens (Nepal time)", ordering="opens_at")
    def opens(self, obj):
        return timezone.localtime(obj.opens_at).strftime("%a %d %b %Y, %H:%M")

    @admin.display(description="Questions", ordering="n_questions")
    def question_count(self, obj):
        return obj.n_questions

    @admin.display(description="Attempts", ordering="n_attempts")
    def attempt_count(self, obj):
        return obj.n_attempts

    @admin.display(description="Ready for class?")
    def preflight(self, obj):
        if not obj or not obj.pk:
            return "Save the quiz, then add its questions with “Import questions”."
        started, submitted = staff_views.attempt_counts(obj)
        return render_to_string(
            "admin/quiz/preflight.html",
            {
                "quiz": obj,
                "checks": staff_views.quiz_checks(obj),
                "summary": staff_views.day_summary(obj),
                "entered": staff_views.entered_count(obj),
                "entries_url": reverse("admin:quiz_quizentry_changelist")
                + f"?quiz__id__exact={obj.pk}",
                "import_url": reverse("admin:quiz_quiz_import_detail", args=[obj.pk]),
                "n_questions": obj.questions.count(),
                "started": started,
                "submitted": submitted,
                "checkin_checks": staff_views.checkin_checks(obj),
            },
        )

    # ----- saving -----

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        if change and any(formset.has_changed() for formset in formsets):
            _regrade_if_taken(self, request, form.instance)

    # ----- buttons on the quiz page and in each row of the list -----

    @action(description="Open entry now", icon="how_to_reg", url_path="open-entry",
            permissions=["change"])
    def open_entry_detail(self, request, object_id):
        return staff_views.open_entry_view(request, self, self._quiz(object_id))

    @action(description="Close entry now", icon="person_off", url_path="close-entry",
            permissions=["change"])
    def close_entry_detail(self, request, object_id):
        return staff_views.close_entry_view(request, self, self._quiz(object_id))

    @action(description="Who entered", icon="how_to_reg", url_path="entries",
            permissions=["view"])
    def entries_detail(self, request, object_id):
        return redirect(
            reverse("admin:quiz_quizentry_changelist")
            + f"?quiz__id__exact={self._quiz(object_id).pk}"
        )

    @action(description="Clear entries", icon="person_remove", variant=ActionVariant.DANGER,
            url_path="clear-entries", permissions=["change"])
    def clear_entries_detail(self, request, object_id):
        quiz = self._quiz(object_id)
        back = reverse("admin:quiz_quiz_change", args=[quiz.pk])
        return self._clear_entries(request, [quiz], back) or redirect(back)

    @action(description="Open now", icon="play_arrow", variant=ActionVariant.PRIMARY,
            url_path="open-now", permissions=["change"])
    def open_now_detail(self, request, object_id):
        return staff_views.open_now_view(request, self, self._quiz(object_id))

    @action(description="Close now", icon="stop", variant=ActionVariant.DANGER,
            url_path="close-now", permissions=["change"])
    def close_now_detail(self, request, object_id):
        return staff_views.close_now_view(request, self, self._quiz(object_id))

    @action(description="Leaderboard", icon="leaderboard", url_path="leaderboard",
            attrs={"target": "_blank"}, permissions=["view"])
    def leaderboard_detail(self, request, object_id):
        return redirect("quiz_leaderboard", pk=self._quiz(object_id).pk)

    @action(description="Answers", icon="fact_check", url_path="answers",
            attrs={"target": "_blank"}, permissions=["view"])
    def answers_detail(self, request, object_id):
        return redirect("quiz_review", pk=self._quiz(object_id).pk)

    @action(description="Import questions", icon="upload", url_path="import",
            permissions=["change"])
    def import_detail(self, request, object_id):
        return staff_views.import_view(request, self, self._quiz(object_id))

    @action(description="Download results (CSV)", icon="download", url_path="results-csv",
            permissions=["view"])
    def export_detail(self, request, object_id):
        return quiz_results_csv(self._quiz(object_id))

    @action(description="See the student page", icon="visibility", url_path="student-page",
            attrs={"target": "_blank"}, permissions=["view"])
    def student_page_detail(self, request, object_id):
        return redirect("quiz_detail", pk=self._quiz(object_id).pk)

    @action(description="Recalculate scores (normally automatic)", icon="calculate", url_path="regrade",
            permissions=["change"])
    def regrade_detail(self, request, object_id):
        quiz = self._quiz(object_id)
        back = reverse("admin:quiz_quiz_change", args=[quiz.pk])
        if request.method != "POST":
            # A link (GET) must never change anything: ask, then recalculate on the POST.
            return render(
                request,
                "admin/quiz/confirm.html",
                {
                    **self.admin_site.each_context(request),
                    "opts": self.model._meta,
                    "title": f"Recalculate scores for “{quiz.title}”?",
                    "notes": [
                        "Every submitted attempt is marked again against the questions and "
                        "correct answers as they are now. This normally happens by itself "
                        "after an edit."
                    ],
                    "submit_label": "Recalculate scores",
                    "cancel_label": "Cancel",
                    "back_url": back,
                },
            )
        quiz.regrade()
        self.message_user(request, f"Scores recalculated for “{quiz.title}”.", messages.SUCCESS)
        return redirect(back)

    @action(description="Delete all attempts", icon="delete", variant=ActionVariant.DANGER,
            url_path="reset", permissions=["change"])
    def reset_detail(self, request, object_id):
        quiz = self._quiz(object_id)
        response = self._reset(request, [quiz], reverse("admin:quiz_quiz_change", args=[quiz.pk]))
        return response or redirect("admin:quiz_quiz_change", quiz.pk)

    # ----- actions on ticked rows of the quiz list -----

    @admin.action(description="Recalculate scores (normally automatic after an edit)",
                  permissions=["change"])
    def regrade(self, request, queryset):
        for quiz in queryset:
            quiz.regrade()
        self.message_user(request, "Scores recalculated.", messages.SUCCESS)

    @admin.action(description="Publish and open now", permissions=["change"])
    def open_now(self, request, queryset):
        # Plain queryset: the changelist one carries count annotations.
        quizzes = list(
            Quiz.objects.filter(pk__in=queryset.values_list("pk", flat=True)).select_related(
                "workshop"
            )
        )
        ready = []
        for quiz in quizzes:
            problems = staff_views.blocking_problems(quiz)
            if problems:
                self.message_user(
                    request,
                    f"“{quiz.title}” was not opened. Fix this first: " + " ".join(problems),
                    messages.ERROR,
                )
            else:
                ready.append(quiz)
        warnings = [
            f"“{quiz.title}”: {warning}"
            for quiz in ready
            for warning in staff_views.open_warnings(quiz)
        ]
        if warnings and request.POST.get("confirm") != "yes":
            # Old results or an unfinished entry step: say what will happen and ask first.
            return render(
                request,
                "admin/quiz/confirm.html",
                {
                    **self.admin_site.each_context(request),
                    "opts": self.model._meta,
                    "title": "Open now?",
                    "notes": ["You are about to open:"],
                    "items": ready,
                    "warnings": warnings,
                    "hidden": [("action", "open_now")] + [("_selected_action", q.pk) for q in ready],
                    "submit_label": "Open now",
                    "cancel_label": "Go back",
                    "back_url": reverse("admin:quiz_quiz_changelist"),
                },
            )
        for quiz in ready:
            staff_views.open_quiz_now(quiz)
        if ready:
            names = ", ".join(f"“{q.title}”" for q in ready)
            self.message_user(request, f"Open now: {names}.", messages.SUCCESS)

    @admin.action(description="Download results (CSV, one quiz)")
    def export_results(self, request, queryset):
        if queryset.count() != 1:
            self.message_user(
                request, "Tick exactly one quiz to download its results.", messages.WARNING
            )
            return None
        return quiz_results_csv(self._quiz(queryset.get().pk))

    @admin.action(description="Delete all attempts (reset quiz for a rerun)",
                  permissions=["change"])
    def reset_attempts(self, request, queryset):
        return self._reset(
            request,
            list(queryset),
            reverse("admin:quiz_quiz_changelist"),
            hidden=[("action", "reset_attempts")] + [("_selected_action", q.pk) for q in queryset],
        )

    def _reset(self, request, quizzes, back_url, hidden=()):
        attempts = Attempt.objects.filter(quiz__in=[q.pk for q in quizzes])
        n = attempts.count()
        if request.method != "POST" or request.POST.get("confirm") != "yes":
            # Results can't be recovered, so show what will go and ask first.
            return render(
                request,
                "admin/quiz/confirm.html",
                {
                    **self.admin_site.each_context(request),
                    "opts": self.model._meta,
                    "title": "Delete all attempts?",
                    "notes": [
                        f"This deletes {_plural(n, 'attempt')}, with every answer and "
                        "leaderboard entry, for:"
                    ],
                    "items": quizzes,
                    "warnings": [
                        "Deleted results cannot be recovered. Download the results first "
                        "if you may need them."
                    ],
                    "after": "Questions are kept and students can take the quiz again. "
                    "The list of students who entered is kept too.",
                    "hidden": hidden,
                    "submit_label": f"Delete {_plural(n, 'attempt')}",
                    "cancel_label": "Keep them",
                    "danger": True,
                    "back_url": back_url,
                },
            )
        attempts.delete()
        for quiz in quizzes:
            clear_leaderboard_cache(quiz)
        self.message_user(
            request,
            f"Deleted {_plural(n, 'attempt')}. Students can take the quiz again.",
            messages.SUCCESS,
        )
        return None


    @admin.action(description="Clear entries (rerun with a different group)",
                  permissions=["change"])
    def clear_entries(self, request, queryset):
        return self._clear_entries(
            request,
            list(queryset),
            reverse("admin:quiz_quiz_changelist"),
            hidden=[("action", "clear_entries")] + [("_selected_action", q.pk) for q in queryset],
        )

    def _clear_entries(self, request, quizzes, back_url, hidden=()):
        entries = QuizEntry.objects.filter(quiz__in=[q.pk for q in quizzes])
        n = entries.count()
        if request.method != "POST" or request.POST.get("confirm") != "yes":
            return render(
                request,
                "admin/quiz/confirm.html",
                {
                    **self.admin_site.each_context(request),
                    "opts": self.model._meta,
                    "title": "Clear entries?",
                    "notes": [
                        f"This removes {_plural(n, 'student')} from the entered list of:"
                    ],
                    "items": quizzes,
                    "after": "Use this when the quiz will be run again with a different "
                    "group. Attempts and scores are not touched; a student who already has "
                    "an attempt still counts as entered.",
                    "warnings": [
                        "Students removed here cannot start the quiz unless entry is opened "
                        "again or you add them by hand."
                    ],
                    "hidden": hidden,
                    "submit_label": f"Clear {_plural(n, 'entry', 'entries')}",
                    "cancel_label": "Keep them",
                    "danger": True,
                    "back_url": back_url,
                },
            )
        entries.delete()
        self.message_user(
            request, f"Cleared {_plural(n, 'entry', 'entries')}.", messages.SUCCESS
        )
        return None


class QuizInline(TabularInline):
    model = Quiz
    fields = [
        "day", "title", "entry_opens_at", "entry_minutes", "opens_at", "open_minutes",
        "time_limit_minutes", "is_published",
    ]
    extra = 0
    show_change_link = True
    verbose_name_plural = "Quizzes (Nepal time; leave “Entry opens” empty for no entry step)"

    def get_formset(self, request, obj=None, **kwargs):
        kwargs.setdefault(
            "labels",
            {
                "day": "Day",
                "entry_opens_at": "Entry opens",
                "entry_minutes": "Entry for (min)",
                "opens_at": "Quiz opens",
                "open_minutes": "Open for (min)",
                "time_limit_minutes": "Timer (min)",
                "is_published": "Published",
            },
        )
        return super().get_formset(request, obj, **kwargs)

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        field = super().formfield_for_dbfield(db_field, request, **kwargs)
        widths = {"title": "min-width: 16rem", "day": "width: 5rem",
                  "open_minutes": "width: 6rem", "time_limit_minutes": "width: 6rem",
                  "entry_minutes": "width: 6rem"}
        if db_field.name in widths:
            field.widget.attrs["style"] = widths[db_field.name]
        if db_field.name == "entry_minutes":
            field.required = False  # empty means the usual 15 minutes
        return field


def _unique_slug(base):
    base = base[:70]
    slug, n = f"{base}-copy", 2
    while Workshop.objects.filter(slug=slug).exists():
        slug, n = f"{base}-copy-{n}", n + 1
    return slug


def duplicate_workshop(workshop):
    """Copy a workshop or event with its quizzes, questions and choices (never attempts or entries).

    The check-in settings are copied ("Activities need check-in" too); the copy gets its own check-in secret (so the
    original's QR codes do not work for it) and no attendance.

    The copy is inactive and its quizzes unpublished, so nothing shows to students
    until an organiser has set the new dates. An event keeps its venue, website,
    texts, partners and length in days. The copy is never featured. Its cover is
    the same stored file as the original's: files are not deleted when a record
    is deleted or its cover is replaced, so neither can remove the other's picture.
    """
    today = timezone.localdate()
    with transaction.atomic():
        copy = Workshop.objects.create(
            name=f"{workshop.name} (copy)"[:200],
            slug=_unique_slug(workshop.slug),
            kind=workshop.kind,
            description=workshop.description,
            starts_on=today,
            ends_on=today + (workshop.last_day - workshop.starts_on) if workshop.ends_on else None,
            venue=workshop.venue,
            website=workshop.website,
            cover=workshop.cover.name or "",
            partnership=workshop.partnership,
            is_active=False,
            is_featured=False,
            checkin_mode=workshop.checkin_mode,  # the secret is new: Workshop.save()
            activities_need_checkin=workshop.activities_need_checkin,
            one_activity_per_student=workshop.one_activity_per_student,
        )
        WorkshopPartner.objects.bulk_create(
            WorkshopPartner(
                workshop=copy, partner_id=link.partner_id, role=link.role, order=link.order
            )
            for link in workshop.partner_links.all()
        )
        for quiz in workshop.quizzes.all():
            new_quiz = Quiz.objects.create(
                workshop=copy,
                title=quiz.title,
                description=quiz.description,
                day=quiz.day,
                opens_at=quiz.opens_at,
                entry_opens_at=quiz.entry_opens_at,
                entry_minutes=quiz.entry_minutes,
                open_minutes=quiz.open_minutes,
                time_limit_minutes=quiz.time_limit_minutes,
                shuffle=quiz.shuffle,
                questions_per_student=quiz.questions_per_student,
                is_published=False,
            )
            for question in quiz.questions.prefetch_related("choices"):
                new_question = Question.objects.create(
                    quiz=new_quiz,
                    text=question.text,
                    explanation=question.explanation,
                    points=question.points,
                    order=question.order,
                )
                Choice.objects.bulk_create(
                    Choice(question=new_question, text=c.text, is_correct=c.is_correct)
                    for c in question.choices.all()
                )
    return copy


class WorkshopPartnerInline(TabularInline):
    model = WorkshopPartner
    fields = ["partner", "role", "order"]
    autocomplete_fields = ["partner"]
    extra = 0
    verbose_name = "partner"
    verbose_name_plural = "Partners shown on the event page (add new ones under “Partners” first)"


@admin.register(Workshop)
class WorkshopAdmin(ModelAdmin):
    list_display = [
        "name", "kind_label", "starts_on", "visibility", "featured", "quiz_count",
        "attended_count", "is_active",
    ]
    list_editable = ["is_active"]
    list_filter = ["kind", "is_active"]
    search_fields = ["name"]
    prepopulated_fields = {"slug": ["name"]}
    fieldsets = [
        (
            None,
            {
                "fields": [
                    "name", "slug", "kind", "description", "starts_on", "is_active",
                    "is_featured",
                ]
            },
        ),
        (
            "Event details",
            {
                "fields": ["ends_on", "venue", "website", "cover", "partnership"],
                "description": "Only shown to students when the kind is “Event”. "
                "A workshop can leave all of this empty.",
            },
        ),
        (
            "Check-in and attendance",
            {
                "fields": ["checkin_mode", "activities_need_checkin", "attendance_note"],
                "description": "How students record that they came, on the days it runs. "
                "Off: no check-in; a student still counts as attending when they enter or "
                "start a quiz. Open: any logged-in student can press “Check in” on the page, "
                "from anywhere. Printed QR code: they have to scan a code you print and put "
                "up at the stall; the link in it can be forwarded. Changing QR code on a "
                "screen: they scan a code on a phone or laptop at the stall that keeps "
                "changing (every minute unless the server is set otherwise), so a forwarded "
                "link stops working. With either QR code, scanning it is the check-in: there "
                "is no button to press. Get the code from the “Check-in QR” button above. "
                "Activities need check-in: a student has to check in that day before they "
                "can enter or start a quiz here; a quiz they have already started can "
                "always be finished.",
            },
        ),
        (
            "Activities",
            {
                "fields": ["one_activity_per_student"],
                "description": "Off: a student can play every activity here. On: a student who "
                "has started one activity cannot start another, so they have to choose (for "
                "example when each activity has its own prize). Staff accounts are not limited.",
            },
        ),
    ]
    readonly_fields = ["attendance_note"]
    inlines = [WorkshopPartnerInline, QuizInline]
    warn_unsaved_form = True
    actions = ["duplicate", "shift_dates", "feature"]
    actions_detail = [
        "standings_detail",
        "student_page_detail",
        "checkin_qr_detail",
        "shift_dates_detail",
        {
            "title": "More",
            "icon": "more_horiz",
            "items": [
                "feature_detail", "export_detail", "attendance_detail",
                "attendance_csv_detail", "new_code_detail", "duplicate_detail",
            ],
        },
    ]
    actions_row = [
        "standings_detail", "export_detail", "checkin_qr_detail", "attendance_detail",
        "shift_dates_detail", "feature_detail", "duplicate_detail",
    ]

    def get_queryset(self, request):
        # Students who attended, counted in the same query as the list (no query per row).
        attended = (
            Attendance.objects.filter(workshop=OuterRef("pk"), user__is_staff=False)
            .order_by()
            .values("workshop")
            .annotate(n=Count("user", distinct=True))
            .values("n")
        )
        return (
            super()
            .get_queryset(request)
            .annotate(
                n_quizzes=Count("quizzes"),
                n_attended=Coalesce(Subquery(attended, output_field=IntegerField()), 0),
            )
        )

    def get_urls(self):
        # What the changing QR code on the stall's screen asks for. Not a button.
        code = path(
            "<path:object_id>/checkin-code/",
            self.admin_site.admin_view(self.checkin_code_view),
            name="quiz_workshop_checkin_code",
        )
        return [code] + super().get_urls()

    def checkin_code_view(self, request, object_id):
        if not self.has_view_permission(request):
            raise PermissionDenied
        return staff_views.checkin_code_json(request, self._workshop(object_id))

    def get_form(self, request, obj=None, **kwargs):
        kwargs.setdefault(
            "help_texts",
            {
                "slug": "Short name used in the web address, e.g. /w/genai-may/ for a "
                "workshop or /events/aws-day/ for an event. Filled in from the name; "
                "letters, numbers and dashes only.",
                "kind": "An event gets a page under Events with its venue, cover picture "
                "and partners. Quizzes and leaderboards work the same for both.",
                "is_active": "Students only see active workshops and events. Leave this off "
                "while you are still preparing.",
                "is_featured": "Show this at the top of the home page. Only one can be "
                "featured: switching it on here takes it off the others. It has to be "
                "active to show.",
                "starts_on": "The first day. Newer ones are listed first.",
                "ends_on": "The last day of an event that runs for several days. Leave "
                "empty for a single day.",
                "venue": "Where the event takes place, e.g. the hall and the city.",
                "website": "The official site of the event. Students get a link to it.",
                "partnership": "A few sentences on how Zenox Academy takes part. Shown on "
                "the event page under “About our partnership”. Plain text.",
                "checkin_mode": "Students check in on this page of the site, on the days "
                "between the first and the last day. Staff accounts are never counted.",
            },
        )
        kwargs.setdefault(
            "labels",
            {
                "is_active": "Active",
                "slug": "Web address name",
                "is_featured": "Featured on the home page",
                "ends_on": "Last day",
                "website": "Official event site",
                "cover": "Cover picture",
                "partnership": "About our partnership",
            },
        )
        return super().get_form(request, obj, **kwargs)

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        field = super().formfield_for_dbfield(db_field, request, **kwargs)
        if db_field.name == "description":
            field.widget.attrs.update({"rows": 3})
        if db_field.name == "partnership":
            field.widget.attrs.update({"rows": 4})
        if db_field.name == "checkin_mode":
            field.required = False  # left out of a posted form, it stays "Off"
        return field

    def _workshop(self, object_id):
        return _object_or_404(Workshop, object_id)

    def save_formset(self, request, form, formset, change):
        for inline_form in formset.forms:
            if getattr(inline_form.instance, "entry_minutes", 0) is None:
                inline_form.instance.entry_minutes = 15
        super().save_formset(request, form, formset, change)

    @admin.display(description="Quizzes", ordering="n_quizzes")
    def quiz_count(self, obj):
        return obj.n_quizzes

    @admin.display(description="Attended", ordering="n_attended")
    def attended_count(self, obj):
        return obj.n_attended

    @admin.display(description="Attendance")
    def attendance_note(self, obj):
        if not obj or not obj.pk:
            return "Nobody yet. Save first."
        today = timezone.localdate()
        counts = Attendance.objects.filter(workshop=obj, user__is_staff=False).aggregate(
            students=Count("user", distinct=True), today=Count("id", filter=Q(day=today))
        )
        return format_html(
            '{} attended in all, {} recorded today. <a class="{}" href="{}">See who attended</a>',
            _plural(counts["students"], "student"),
            counts["today"],
            LINK,
            reverse("admin:quiz_attendance_changelist") + f"?workshop__id__exact={obj.pk}",
        )

    @display(description="Students see it?", label={"Visible": "success", "Hidden": "warning"})
    def visibility(self, obj):
        return "Visible" if obj.is_active else "Hidden"

    @display(description="Kind", ordering="kind", label={"Event": "info", "Workshop": "default"})
    def kind_label(self, obj):
        return obj.get_kind_display()

    @display(description="Home page", ordering="is_featured", label={"Featured": "success"})
    def featured(self, obj):
        return "Featured" if obj.is_featured else ""

    # ----- buttons on the workshop page and in each row of the list -----

    @action(description="Standings", icon="leaderboard", url_path="standings",
            attrs={"target": "_blank"}, permissions=["view"])
    def standings_detail(self, request, object_id):
        return redirect("workshop_leaderboard", slug=self._workshop(object_id).slug)

    @action(description="See the student page", icon="visibility", url_path="student-page",
            attrs={"target": "_blank"}, permissions=["view"])
    def student_page_detail(self, request, object_id):
        return redirect(self._workshop(object_id).get_absolute_url())

    @action(description="Feature on home page", icon="star", url_path="feature",
            permissions=["change"])
    def feature_detail(self, request, object_id):
        workshop = self._workshop(object_id)
        back = reverse("admin:quiz_workshop_change", args=[workshop.pk])
        if request.method != "POST":
            # A link (GET) must never change anything: ask, then feature on the POST.
            current = Workshop.objects.filter(is_featured=True).exclude(pk=workshop.pk).first()
            notes = [
                "It is shown in the panel at the top of the home page, with a button to "
                "its page. Only one can be featured at a time."
            ]
            if current:
                notes.append(f"“{current.name}” is featured now and will be replaced.")
            return render(
                request,
                "admin/quiz/confirm.html",
                {
                    **self.admin_site.each_context(request),
                    "opts": self.model._meta,
                    "title": f"Feature “{workshop.name}” on the home page?",
                    "notes": notes,
                    "warnings": [] if workshop.is_active else [
                        "This one is hidden from students. It shows on the home page once "
                        "you make it active."
                    ],
                    "submit_label": "Feature on home page",
                    "cancel_label": "Cancel",
                    "back_url": back,
                },
            )
        self._feature(request, workshop)
        return redirect(back)

    def _feature(self, request, workshop):
        workshop.is_featured = True
        workshop.save()  # Workshop.save() takes the others off the home page
        self.message_user(
            request,
            f"“{workshop.name}” is now featured on the home page."
            + ("" if workshop.is_active else " It is hidden, so make it active to show it."),
            messages.SUCCESS,
        )

    @action(description="Download standings (CSV)", icon="download", url_path="results-csv",
            permissions=["view"])
    def export_detail(self, request, object_id):
        return workshop_results_csv(self._workshop(object_id))

    @action(description="Check-in QR", icon="qr_code_2", url_path="checkin-qr",
            permissions=["view"])
    def checkin_qr_detail(self, request, object_id):
        return staff_views.checkin_qr_view(request, self, self._workshop(object_id))

    @action(description="New check-in code", icon="autorenew", variant=ActionVariant.DANGER,
            url_path="new-code", permissions=["change"])
    def new_code_detail(self, request, object_id):
        return staff_views.new_code_view(request, self, self._workshop(object_id))

    @action(description="Who attended", icon="event_available", url_path="attendance",
            permissions=["view"])
    def attendance_detail(self, request, object_id):
        return redirect(
            reverse("admin:quiz_attendance_changelist")
            + f"?workshop__id__exact={self._workshop(object_id).pk}"
        )

    @action(description="Download attendance (CSV)", icon="download",
            url_path="attendance-csv", permissions=["view"])
    def attendance_csv_detail(self, request, object_id):
        return workshop_attendance_csv(self._workshop(object_id))

    @action(description="Move quiz dates", icon="event", url_path="shift-dates",
            permissions=["change"])
    def shift_dates_detail(self, request, object_id):
        return staff_views.shift_dates_view(request, self, self._workshop(object_id))

    @action(description="Duplicate", icon="content_copy", url_path="duplicate",
            permissions=["change"])
    def duplicate_detail(self, request, object_id):
        workshop = self._workshop(object_id)
        back = reverse("admin:quiz_workshop_change", args=[workshop.pk])
        if request.method == "POST":
            copy = duplicate_workshop(workshop)
            self.message_user(
                request,
                f"Created “{copy.name}”. It is hidden from students. Next: choose the date "
                "of its first quiz, then rename it and make it active.",
                messages.SUCCESS,
            )
            return redirect("admin:quiz_workshop_shift_dates_detail", copy.pk)
        n = workshop.quizzes.count()
        return render(
            request,
            "admin/quiz/confirm.html",
            {
                **self.admin_site.each_context(request),
                "opts": self.model._meta,
                "title": f"Duplicate “{workshop.name}”?",
                "notes": [
                    f"This makes a new workshop with the same {_plural(n, 'quiz', 'quizzes')} "
                    "and all their questions, for the next batch of students.",
                    "No results are copied. The copy starts hidden and its quizzes "
                    "unpublished, so students see nothing until you are ready.",
                ],
                "submit_label": "Duplicate workshop",
                "cancel_label": "Cancel",
                "back_url": back,
            },
        )

    # ----- actions on ticked rows of the workshop list -----

    @admin.action(description="Duplicate workshop with its quizzes and questions (no attempts)",
                  permissions=["change"])
    def duplicate(self, request, queryset):
        names = [duplicate_workshop(w).name for w in queryset]
        self.message_user(
            request,
            "Created hidden copy: " + ", ".join(names) + ". Use “Move quiz dates” on it, "
            "then make it active and publish its quizzes.",
            messages.SUCCESS,
        )

    @admin.action(description="Feature on home page (one only)", permissions=["change"])
    def feature(self, request, queryset):
        if queryset.count() != 1:
            self.message_user(
                request, "Tick exactly one to feature it on the home page.", messages.WARNING
            )
            return None
        # A plain object: the changelist queryset carries a count annotation.
        self._feature(request, self._workshop(queryset.get().pk))

    @admin.action(description="Move quiz dates (one workshop)")
    def shift_dates(self, request, queryset):
        if queryset.count() != 1:
            self.message_user(
                request, "Tick exactly one workshop to move its quiz dates.", messages.WARNING
            )
            return None
        return redirect("admin:quiz_workshop_shift_dates_detail", queryset.get().pk)


@admin.register(Partner)
class PartnerAdmin(ModelAdmin):
    """Organisations shown on event pages. Attach one to an event on the event's own page."""

    list_display = ["logo_thumb", "name", "url", "used_on"]
    list_display_links = ["logo_thumb", "name"]
    search_fields = ["name"]  # also what the partner box on the event page searches
    fields = ["name", "logo", "url", "description"]

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("links__workshop")

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        field = super().formfield_for_dbfield(db_field, request, **kwargs)
        if db_field.name == "description":
            field.widget.attrs.update({"rows": 3})
        return field

    @admin.display(description="Logo")
    def logo_thumb(self, obj):
        if not obj.logo:
            return "No logo yet"
        return format_html(
            '<img src="{}" alt="" width="96" height="48" loading="lazy" '
            'style="width: 6rem; height: 3rem; object-fit: contain; background: #fff; '
            'border-radius: 4px; padding: 2px">',
            obj.logo.url,
        )

    @admin.display(description="Shown on")
    def used_on(self, obj):
        names = [link.workshop.name for link in obj.links.all()]
        return ", ".join(names) if names else "Not attached to an event yet"


@admin.register(Question)
class QuestionAdmin(ModelAdmin):
    list_display = ["text", "quiz", "order", "points", "correct_choice"]
    list_editable = ["order", "points"]
    list_filter = ["quiz__workshop", ("quiz", QuizDropdownFilter)]
    list_filter_submit = True
    list_select_related = ["quiz__workshop"]
    list_per_page = 50
    ordering = ["-quiz__workshop__starts_on", "quiz__day", "quiz_id", "order", "id"]
    search_fields = ["text"]
    fields = ["quiz", "text", "explanation", "points", "order"]
    inlines = [ChoiceInline]
    warn_unsaved_form = True

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("choices")

    def get_form(self, request, obj=None, **kwargs):
        kwargs.setdefault(
            "help_texts",
            {
                "order": "Position in the quiz: lower numbers come first.",
                "points": "How much a correct answer is worth.",
            },
        )
        return super().get_form(request, obj, **kwargs)

    @admin.display(description="Correct answer")
    def correct_choice(self, obj):
        choices = list(obj.choices.all())
        correct = [c.text for c in choices if c.is_correct]
        problem = staff_views.question_problem(len(choices), len(correct))
        if problem:
            return format_html(
                '<span class="font-semibold text-red-700 dark:text-red-400">Needs fixing: {}</span>',
                problem,
            )
        return correct[0]

    # Anything that changes the answer key or the points changes scores already given.

    def changelist_view(self, request, extra_context=None):
        response = super().changelist_view(request, extra_context)
        for quiz in Quiz.objects.filter(pk__in=getattr(request, "_regrade_quizzes", ())):
            _regrade_if_taken(self, request, quiz)
        return response

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        if change and "points" in form.changed_data:
            request._regrade_quizzes = {*getattr(request, "_regrade_quizzes", ()), obj.quiz_id}

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        if change and (form.has_changed() or any(f.has_changed() for f in formsets)):
            request._regrade_quizzes = set()  # done here, not again by changelist_view
            _regrade_if_taken(self, request, form.instance.quiz)

    def delete_model(self, request, obj):
        quiz = obj.quiz
        super().delete_model(request, obj)
        _regrade_if_taken(self, request, quiz)

    def delete_queryset(self, request, queryset):
        quizzes = list(Quiz.objects.filter(questions__in=queryset).distinct())
        super().delete_queryset(request, queryset)
        for quiz in quizzes:
            _regrade_if_taken(self, request, quiz)


class AnswerInline(TabularInline):
    model = Answer
    extra = 0
    can_delete = False
    fields = ["question", "choice", "was_right"]
    readonly_fields = ["question", "choice", "was_right"]
    verbose_name_plural = "Answers this student picked"

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("question", "choice")

    def has_add_permission(self, request, obj=None):
        return False

    @display(description="Result", label={"Correct": "success", "Wrong": "danger"})
    def was_right(self, obj):
        return "Correct" if obj.choice.is_correct else "Wrong"


class AttemptStatusFilter(admin.SimpleListFilter):
    title = "status"
    parameter_name = "status"

    def lookups(self, request, model_admin):
        return [("submitted", "Submitted"), ("open", "Not submitted yet")]

    def queryset(self, request, queryset):
        if self.value() == "submitted":
            return queryset.filter(submitted_at__isnull=False)
        if self.value() == "open":
            return queryset.filter(submitted_at__isnull=True)
        return queryset


@admin.register(Attempt)
class AttemptAdmin(ModelAdmin):
    """One row per student per quiz. Delete an attempt to let that student retake the quiz."""

    list_display = [
        "student", "email", "quiz_name", "workshop_name", "status_label", "result",
        "time_taken", "submitted_at",
    ]
    list_display_links = ["student"]
    ordering = ["-started_at"]
    list_filter = ["quiz__workshop", ("quiz", QuizDropdownFilter), AttemptStatusFilter]
    list_filter_submit = True
    list_select_related = ["user", "quiz__workshop"]
    search_fields = ["user__username", "user__first_name", "user__last_name", "user__email"]
    search_help_text = "Search by student name or email."
    fields = [
        "student_link", "quiz", "status_label", "result", "time_taken", "started_at",
        "submitted_at", "retake_note",
    ]
    readonly_fields = fields
    inlines = [AnswerInline]

    def has_add_permission(self, request):
        return False

    @admin.display(description="Student", ordering="user__first_name")
    def student(self, obj):
        return obj.user.first_name or obj.user.username

    @admin.display(description="Email", ordering="user__username")
    def email(self, obj):
        return obj.user.email or obj.user.username

    @admin.display(description="Quiz", ordering="quiz__day")
    def quiz_name(self, obj):
        return _quiz_name(obj.quiz)

    @admin.display(description="Workshop", ordering="quiz__workshop__name")
    def workshop_name(self, obj):
        return _workshop_name(obj.quiz)

    @admin.display(description="Student")
    def student_link(self, obj):
        return format_html(
            '<a class="{}" href="{}">{}</a> ({})',
            LINK,
            reverse("admin:auth_user_change", args=[obj.user_id]),
            obj.user.first_name or obj.user.username,
            obj.user.email or obj.user.username,
        )

    @display(
        description="Status",
        label={"Submitted": "success", "In progress": "info", "Time ran out": "warning"},
    )
    def status_label(self, obj):
        if obj.submitted_at:
            return "Submitted"
        return "Time ran out" if timezone.now() > obj.deadline else "In progress"

    @admin.display(description="Score", ordering="score")
    def result(self, obj):
        return f"{obj.score} / {obj.max_score}" if obj.submitted_at else "–"

    @admin.display(description="Time taken", ordering="duration_ms")
    def time_taken(self, obj):
        return duration(obj.duration_ms) if obj.submitted_at else "–"

    @admin.display(description="Let this student retake")
    def retake_note(self, obj):
        return (
            "Delete this attempt (button at the bottom). The student can then start the quiz "
            "again while it is open."
        )

    # Deleting attempts changes leaderboards: drop the cached rows straight away.

    def delete_model(self, request, obj):
        quiz = obj.quiz
        super().delete_model(request, obj)
        clear_leaderboard_cache(quiz)

    def delete_queryset(self, request, queryset):
        quizzes = list(Quiz.objects.filter(attempts__in=queryset).distinct())
        super().delete_queryset(request, queryset)
        for quiz in quizzes:
            clear_leaderboard_cache(quiz)


@admin.register(QuizEntry)
class QuizEntryAdmin(ModelAdmin):
    """Who entered a quiz. Add a student here to let a latecomer in as an exception."""

    list_display = ["student", "email", "quiz_name", "workshop_name", "entered_at", "took_it"]
    ordering = ["-created_at"]
    list_display_links = ["student"]
    list_filter = ["quiz__workshop", ("quiz", QuizDropdownFilter)]
    list_filter_submit = True
    list_select_related = ["user", "quiz__workshop"]
    search_fields = ["user__username", "user__first_name", "user__last_name", "user__email"]
    search_help_text = "Search by student name or email."
    autocomplete_fields = ["user", "quiz"]
    fields = ["user", "quiz"]

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(
            n_attempts=Count("quiz__attempts", filter=Q(quiz__attempts__user=F("user")))
        )

    def get_form(self, request, obj=None, **kwargs):
        kwargs.setdefault("labels", {"user": "Student"})
        kwargs.setdefault(
            "help_texts",
            {
                "user": "Type part of the name or email.",
                "quiz": "Type part of the quiz title. Adding a student here lets them start "
                "this quiz even though entry is over.",
            },
        )
        return super().get_form(request, obj, **kwargs)

    @admin.display(description="Student", ordering="user__first_name")
    def student(self, obj):
        return obj.user.first_name or obj.user.username

    @admin.display(description="Email", ordering="user__username")
    def email(self, obj):
        return obj.user.email or obj.user.username

    @admin.display(description="Quiz", ordering="quiz__day")
    def quiz_name(self, obj):
        return _quiz_name(obj.quiz)

    @admin.display(description="Workshop", ordering="quiz__workshop__name")
    def workshop_name(self, obj):
        return _workshop_name(obj.quiz)

    @admin.display(description="Entered at", ordering="created_at")
    def entered_at(self, obj):
        return timezone.localtime(obj.created_at).strftime("%a %d %b %Y, %H:%M")

    @display(description="Took the quiz?", label={"Yes": "success", "Not yet": "default"})
    def took_it(self, obj):
        return "Yes" if obj.n_attempts else "Not yet"


class AttendanceForm(forms.ModelForm):
    class Meta:
        model = Attendance
        fields = ["user", "workshop", "day"]

    def clean_user(self):
        user = self.cleaned_data["user"]
        if user.is_staff:
            raise ValidationError("Staff accounts are not counted for attendance.")
        return user


@admin.register(Attendance)
class AttendanceAdmin(ModelAdmin):
    """Who was at an event or workshop, one row per student per day.

    Rows appear when a student checks in or takes part in a quiz. Add a student
    here by hand when they were there but could not check in.
    """

    form = AttendanceForm
    list_display = ["student", "email", "programme", "day", "recorded_at", "source_label"]
    list_display_links = ["student"]
    ordering = ["-created_at"]
    list_filter = ["workshop", "day", "source"]
    list_filter_submit = True
    list_select_related = ["user", "workshop"]
    search_fields = ["user__username", "user__first_name", "user__last_name", "user__email"]
    search_help_text = "Search by student name or email."
    autocomplete_fields = ["user", "workshop"]
    fields = ["user", "workshop", "day"]
    actions = ["export_csv"]

    def get_form(self, request, obj=None, **kwargs):
        kwargs.setdefault("labels", {"user": "Student", "workshop": "Event or workshop"})
        kwargs.setdefault(
            "help_texts",
            {
                "user": "Type part of the name or email.",
                "workshop": "Type part of its name.",
                "day": "The day they were there. One row per student per day.",
            },
        )
        return super().get_form(request, obj, **kwargs)

    def get_readonly_fields(self, request, obj=None):
        # A record is added or deleted, never rewritten.
        return ["user", "workshop", "day", "source", "created_at"] if obj else []

    def get_fields(self, request, obj=None):
        return ["user", "workshop", "day", "source", "created_at"] if obj else self.fields

    def save_model(self, request, obj, form, change):
        if not change:
            obj.source = Attendance.STAFF  # added by hand
        super().save_model(request, obj, form, change)

    @admin.display(description="Student", ordering="user__first_name")
    def student(self, obj):
        return obj.user.first_name or obj.user.username

    @admin.display(description="Email", ordering="user__username")
    def email(self, obj):
        return obj.user.email or obj.user.username

    @admin.display(description="Event or workshop", ordering="workshop__name")
    def programme(self, obj):
        return Truncator(obj.workshop.name).chars(40)

    @admin.display(description="Time", ordering="created_at")
    def recorded_at(self, obj):
        return timezone.localtime(obj.created_at).strftime("%a %d %b %Y, %H:%M")

    @display(
        description="How",
        ordering="source",
        label={"Checked in": "success", "Took part in a quiz": "info",
               "Added by an organiser": "warning"},
    )
    def source_label(self, obj):
        return obj.get_source_display()

    @admin.action(description="Download attendance (CSV)")
    def export_csv(self, request, queryset):
        # A plain queryset of the ticked rows (the list's own is ordered and joined).
        return attendance_csv(Attendance.objects.filter(pk__in=queryset.values("pk")))


admin.site.unregister(User)
admin.site.unregister(Group)  # organisers don't need permission groups


class StudentCreationForm(UserCreationForm):
    class Meta(UserCreationForm.Meta):
        labels = {"username": "Email"}
        help_texts = {
            "username": "The student logs in with this email address. Type it in lower case."
        }

    def clean_username(self):
        return super().clean_username().strip().lower()


class SignupSourceFilter(admin.SimpleListFilter):
    """Students by the event or workshop whose page they signed up from."""

    title = "signed up from"
    parameter_name = "from"

    def lookups(self, request, model_admin):
        rows = Workshop.objects.filter(signups__isnull=False).distinct().order_by("-starts_on")
        return [(str(w.pk), w.name) for w in rows] + [("none", "Home page (no event)")]

    def queryset(self, request, queryset):
        value = self.value()
        if value == "none":
            return queryset.filter(signup_source__isnull=False, signup_source__workshop__isnull=True)
        if value and value.isdigit():
            return queryset.filter(signup_source__workshop_id=int(value))
        return queryset


class StudentProfileInline(TabularInline):
    """The student's phone, on their own page. Optional: older accounts have none."""

    model = StudentProfile
    fields = ["phone"]
    extra = 0
    max_num = 1
    can_delete = False
    verbose_name_plural = "Phone"


@admin.register(User)
class StudentAdmin(BaseUserAdmin, ModelAdmin):
    """Students and staff. Reset a forgotten password from the student's page."""

    form = UserChangeForm
    add_form = StudentCreationForm
    change_password_form = AdminPasswordChangeForm

    list_display = [
        "full_name", "email_address", "phone", "signed_up_from", "date_joined",
        "quizzes_submitted", "total_score", "is_staff",
    ]
    inlines = [StudentProfileInline]
    list_display_links = ["full_name", "email_address"]
    list_filter = [SignupSourceFilter, "is_staff", "is_active"]
    list_select_related = ["signup_source__workshop", "profile"]

    @admin.display(description="Phone", ordering="profile__phone")
    def phone(self, obj):
        profile = getattr(obj, "profile", None)
        return (profile.phone if profile else None) or "–"

    @admin.display(description="Signed up from", ordering="signup_source__workshop__name")
    def signed_up_from(self, obj):
        source = getattr(obj, "signup_source", None)
        if source is None:
            return "–"
        return source.workshop.name if source.workshop else "Home page"
    list_filter_submit = True
    search_fields = ["first_name", "last_name", "email", "username", "profile__phone"]
    search_help_text = "Search by name, email or phone."
    ordering = ["-date_joined"]
    readonly_fields = ["quiz_results", "last_login", "date_joined"]
    fieldsets = [
        (
            None,
            {
                "fields": ["first_name", "email", "username", "password"],
                "description": "To reset a forgotten password, use the link under “Password”, "
                "type a new one and tell the student.",
            },
        ),
        ("Quiz results", {"fields": ["quiz_results"]}),
        (
            "Access",
            {
                "fields": ["is_active", "is_staff", "is_superuser", "last_login", "date_joined"],
                "classes": ["collapse"],
            },
        ),
    ]

    def get_queryset(self, request):
        submitted = Q(attempts__submitted_at__isnull=False)
        return (
            super()
            .get_queryset(request)
            .annotate(
                n_submitted=Count("attempts", filter=submitted),
                sum_score=Sum("attempts__score", filter=submitted),
            )
        )

    def get_form(self, request, obj=None, **kwargs):
        if obj is not None:
            kwargs.setdefault(
                "labels", {"first_name": "Full name", "username": "Login email"}
            )
            kwargs.setdefault(
                "help_texts",
                {
                    "first_name": "Shown on the leaderboards.",
                    "username": "What the student types to log in. Keep it the same as the email.",
                    "is_staff": "Staff can log in to this admin and never appear on leaderboards.",
                    "is_superuser": "Needed for a staff account to manage everything here.",
                    "is_active": "Untick to stop this person logging in without deleting "
                    "their results.",
                },
            )
        return super().get_form(request, obj, **kwargs)

    def save_model(self, request, obj, form, change):
        if not change and not obj.email and "@" in obj.username:
            obj.email = obj.username
        super().save_model(request, obj, form, change)

    @admin.display(description="Full name", ordering="first_name")
    def full_name(self, obj):
        return obj.get_full_name() or "(no name)"

    @admin.display(description="Email", ordering="username")
    def email_address(self, obj):
        return obj.email or obj.username

    @admin.display(description="Quizzes submitted", ordering="n_submitted")
    def quizzes_submitted(self, obj):
        return obj.n_submitted

    @admin.display(description="Total score", ordering="sum_score")
    def total_score(self, obj):
        return obj.sum_score or 0

    @admin.display(description="Quizzes taken")
    def quiz_results(self, obj):
        attempts = list(
            Attempt.objects.filter(user=obj)
            .select_related("quiz__workshop")
            .order_by("-started_at")
        )
        if not attempts:
            return "This student has not started any quiz yet."
        rows = [
            [
                _workshop_name(a.quiz),
                _quiz_name(a.quiz),
                f"{a.score} / {a.max_score}" if a.submitted_at else "not submitted",
                duration(a.duration_ms) if a.submitted_at else "–",
                timezone.localtime(a.started_at).strftime("%d %b %Y, %H:%M"),
                format_html(
                    '<a class="{}" href="{}">Open</a>',
                    LINK, reverse("admin:quiz_attempt_change", args=[a.pk]),
                ),
            ]
            for a in attempts
        ]
        return render_to_string(
            "unfold/components/table.html",
            {
                "table": {
                    "headers": ["Workshop", "Quiz", "Score", "Time taken", "Started", "Attempt"],
                    "rows": rows,
                },
            },
        )

    # Deleting a student deletes their attempts: drop the cached leaderboards they were on.

    def delete_model(self, request, obj):
        quizzes = list(Quiz.objects.filter(attempts__user=obj).distinct())
        super().delete_model(request, obj)
        for quiz in quizzes:
            clear_leaderboard_cache(quiz)

    def delete_queryset(self, request, queryset):
        quizzes = list(Quiz.objects.filter(attempts__user__in=queryset).distinct())
        super().delete_queryset(request, queryset)
        for quiz in quizzes:
            clear_leaderboard_cache(quiz)

